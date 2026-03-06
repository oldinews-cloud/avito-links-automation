#!/usr/bin/env python3
"""
avito_link_watcher.py

MVP-скрипт для отслеживания новых сообщений в чатах Avito и автопереотправки
https-ссылок отдельным сообщением в тот же чат.

Важно:
- Работает с уже открытым/авторизованным Chrome через CDP.
- Использует MutationObserver в самой странице (без таймерного опроса DOM).
- Ключевые селекторы вынесены в конфиг и требуют подстройки под ваш UI Avito.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

from playwright.sync_api import Browser, BrowserContext, Error, Page, TimeoutError, sync_playwright


# =========================
# Конфиг селекторов Avito
# =========================
# Подберите рабочие селекторы в DevTools (F12) и оставьте самые стабильные.
# Можно использовать data-marker, role, aria-label и другие устойчивые атрибуты.
SELECTORS: Dict[str, List[str]] = {
    # Контейнер с сообщениями текущего чата
    "messages_container": [
        "[data-marker='chat-messages/list']",
        "[data-marker='chat/messageList']",
        "main [role='log']",
        "main",
    ],
    # Корневой элемент одного сообщения
    "message_item": [
        "[data-marker='chat/message']",
        "[data-marker='message']",
        "[class*='message']",
    ],
    # Текст сообщения
    "message_text": [
        "[data-marker='chat/message/text']",
        "[data-marker='message/text']",
        "[class*='message-text']",
        "a, span, div, p",
    ],
    # Признак исходящего (вашего) сообщения
    "message_outgoing": [
        "[data-marker='chat/message/out']",
        "[class*='outgoing']",
        "[class*='mine']",
        "[data-is-outgoing='true']",
    ],
    # Ввод текста в текущем чате
    "chat_input": [
        "textarea[data-marker='chat/input']",
        "[contenteditable='true'][role='textbox']",
        "textarea",
    ],
    # Кнопка отправки (если Enter не отправляет)
    "chat_send_button": [
        "button[data-marker='chat/send']",
        "button[type='submit']",
        "button[aria-label*='Отправ']",
    ],
    # Элемент чата в списке диалогов
    "chat_list_item": [
        "[data-marker='chat-list/item']",
        "[class*='chat-item']",
        "a[href*='/messenger/']",
    ],
    # Непрочитанный индикатор чата
    "chat_unread_badge": [
        "[data-marker='chat-list/unread']",
        "[class*='unread']",
        "[aria-label*='непрочит']",
    ],
}

# Ищем только URL, начинающиеся с https://
HTTPS_URL_RE = re.compile(r"https://[^\s<>'\"]+")


@dataclass(frozen=True)
class IncomingLinkEvent:
    chat_key: str
    message_key: str
    url: str


class AvitoLinkWatcher:
    def __init__(
        self,
        cdp_url: str,
        chats_url_substring: str = "avito.ru/messenger",
        dry_run: bool = False,
        headless_fallback: bool = False,
    ) -> None:
        self.cdp_url = cdp_url
        self.chats_url_substring = chats_url_substring
        self.dry_run = dry_run
        self.headless_fallback = headless_fallback

        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

        # Дедупликация: (chat_key, message_key, url)
        self.processed_links: Set[IncomingLinkEvent] = set()
        # Доп. защита по хэшу текста сообщения внутри конкретного чата
        self.processed_message_fingerprints: Set[Tuple[str, str]] = set()

        self.running = True

    def run_forever(self) -> None:
        with sync_playwright() as p:
            self._connect_browser(p)
            assert self.page is not None

            self._install_binding_and_observer(self.page)
            logging.info("Watcher запущен. Ожидание новых событий...")

            while self.running:
                try:
                    self.page.wait_for_timeout(1000)
                except Error as exc:
                    logging.exception("Ошибка в основном цикле: %s", exc)
                    time.sleep(1)

    def stop(self) -> None:
        self.running = False

    def _connect_browser(self, p) -> None:
        try:
            self.browser = p.chromium.connect_over_cdp(self.cdp_url)
            logging.info("Подключено к Chrome по CDP: %s", self.cdp_url)
        except Exception as exc:
            logging.exception("Не удалось подключиться к Chrome по CDP: %s", exc)
            if not self.headless_fallback:
                raise
            logging.warning("Пробуем headless fallback (без сохраненной сессии).")
            self.browser = p.chromium.launch(headless=True)

        contexts = self.browser.contexts
        if contexts:
            self.context = contexts[0]
        else:
            self.context = self.browser.new_context()

        page = self._pick_page(self.context.pages)
        if page is None:
            page = self.context.new_page()
            page.goto("https://www.avito.ru/messenger", wait_until="domcontentloaded")

        self.page = page
        logging.info("Используется вкладка: %s", self.page.url)

    def _pick_page(self, pages: Iterable[Page]) -> Optional[Page]:
        for page in pages:
            if self.chats_url_substring in page.url:
                return page
        return next(iter(pages), None)

    def _install_binding_and_observer(self, page: Page) -> None:
        def handle_dom_event(source, payload):
            """Колбэк из MutationObserver внутри страницы."""
            try:
                event_type = payload.get("type")
                if event_type == "new_message":
                    self._on_new_message(payload)
                elif event_type == "new_unread_chat":
                    self._on_new_unread_chat(payload)
            except Exception as exc:
                logging.exception("Ошибка обработки DOM-события: %s", exc)

        page.expose_binding("__avitoWatcherEvent", handle_dom_event)

        observer_js = """
        (() => {
          const SELECTORS = JSON.parse(document.documentElement.getAttribute('data-avito-selectors'));
          const firstMatch = (arr) => {
            for (const s of arr) {
              const el = document.querySelector(s);
              if (el) return el;
            }
            return null;
          };
          const allMatches = (arr, root=document) => {
            const out = [];
            for (const s of arr) {
              out.push(...root.querySelectorAll(s));
            }
            return out;
          };

          const seenNodes = new WeakSet();

          const extractMessageData = (msgEl) => {
            let text = '';
            const textCandidates = allMatches(SELECTORS.message_text, msgEl);
            if (textCandidates.length) {
              text = textCandidates.map(e => (e.innerText || e.textContent || '').trim()).join(' ').trim();
            } else {
              text = (msgEl.innerText || msgEl.textContent || '').trim();
            }

            let isOutgoing = false;
            for (const sel of SELECTORS.message_outgoing) {
              if (msgEl.matches(sel) || msgEl.querySelector(sel)) {
                isOutgoing = true;
                break;
              }
            }

            const messageId = msgEl.getAttribute('data-message-id') || msgEl.id || '';

            // Пробуем определить ключ чата через URL или data-атрибуты
            const chatKey = (location.pathname + location.search) || 'unknown-chat';

            return { text, isOutgoing, messageId, chatKey };
          };

          const processAddedNode = (node) => {
            if (!(node instanceof Element)) return;
            if (seenNodes.has(node)) return;
            seenNodes.add(node);

            // Новые сообщения
            const messageSelectors = SELECTORS.message_item;
            const messageRoots = [];
            for (const s of messageSelectors) {
              if (node.matches && node.matches(s)) messageRoots.push(node);
              messageRoots.push(...node.querySelectorAll(s));
            }

            for (const msgEl of messageRoots) {
              const data = extractMessageData(msgEl);
              if (!data.text) continue;
              window.__avitoWatcherEvent({
                type: 'new_message',
                payload: data,
              });
            }

            // Новые непрочитанные чаты
            const unread = allMatches(SELECTORS.chat_unread_badge, node);
            for (const badge of unread) {
              const chatItem = badge.closest(SELECTORS.chat_list_item.join(','));
              if (!chatItem) continue;

              const chatHref = chatItem.getAttribute('href') || chatItem.querySelector('a[href]')?.getAttribute('href') || '';
              const chatKey = chatHref || chatItem.getAttribute('data-chat-id') || chatItem.id || '';
              window.__avitoWatcherEvent({
                type: 'new_unread_chat',
                payload: { chatKey },
              });
            }
          };

          const root = document.body || document.documentElement;
          const observer = new MutationObserver((mutations) => {
            for (const m of mutations) {
              for (const n of m.addedNodes) {
                processAddedNode(n);
              }
            }
          });

          observer.observe(root, { childList: true, subtree: true });
          window.__avitoMutationObserver = observer;
          console.log('[AvitoWatcher] MutationObserver установлен');
        })();
        """

        page.evaluate("(selectors) => document.documentElement.setAttribute('data-avito-selectors', JSON.stringify(selectors))", SELECTORS)
        page.evaluate(observer_js)

    def _on_new_unread_chat(self, payload: Dict) -> None:
        chat_key = payload.get("chatKey", "").strip()
        if not chat_key:
            return
        logging.info("Новый непрочитанный чат обнаружен: %s", chat_key)
        # MVP: оставляем лог. При необходимости можно добавить авто-клик по чату.

    def _on_new_message(self, envelope: Dict) -> None:
        payload = envelope.get("payload", {}) if "payload" in envelope else envelope
        text = (payload.get("text") or "").strip()
        is_outgoing = bool(payload.get("isOutgoing"))
        chat_key = (payload.get("chatKey") or "unknown-chat").strip()
        message_id = (payload.get("messageId") or "").strip()

        if not text:
            return

        msg_fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if (chat_key, msg_fingerprint) in self.processed_message_fingerprints:
            return

        self.processed_message_fingerprints.add((chat_key, msg_fingerprint))
        logging.info("Новое сообщение: chat=%s outgoing=%s text=%r", chat_key, is_outgoing, text[:200])

        # Не реагируем на собственные сообщения
        if is_outgoing:
            return

        urls = HTTPS_URL_RE.findall(text)
        if not urls:
            return

        for url in urls:
            event = IncomingLinkEvent(
                chat_key=chat_key,
                message_key=message_id or msg_fingerprint,
                url=url,
            )

            if event in self.processed_links:
                logging.info("Ссылка пропущена как дубль: %s", url)
                continue

            logging.info("Ссылка найдена: %s", url)

            if self.dry_run:
                logging.info("[DRY-RUN] Отправка пропущена: %s", url)
                self.processed_links.add(event)
                continue

            ok = self._send_message_to_current_chat(url)
            if ok:
                self.processed_links.add(event)
                logging.info("Ссылка отправлена: %s", url)
            else:
                logging.error("Не удалось отправить ссылку: %s", url)

    def _send_message_to_current_chat(self, text: str) -> bool:
        assert self.page is not None

        try:
            input_selector = self._first_existing_selector(self.page, SELECTORS["chat_input"])
            if not input_selector:
                logging.error("Не найдено поле ввода чата. Проверьте SELECTORS['chat_input']")
                return False

            input_el = self.page.locator(input_selector).first
            input_el.click(timeout=3000)

            tag_name = input_el.evaluate("el => el.tagName.toLowerCase()")
            is_contenteditable = input_el.evaluate("el => !!el.isContentEditable")

            if tag_name == "textarea":
                input_el.fill(text, timeout=3000)
                input_el.press("Enter")
            elif is_contenteditable:
                input_el.evaluate(
                    "(el, value) => { el.textContent = value; el.dispatchEvent(new Event('input', { bubbles: true })); }",
                    text,
                )
                input_el.press("Enter")
            else:
                input_el.fill(text, timeout=3000)
                input_el.press("Enter")

            # Если Enter не отправляет — пробуем кнопку
            self.page.wait_for_timeout(350)
            send_sel = self._first_existing_selector(self.page, SELECTORS["chat_send_button"])
            if send_sel:
                maybe_btn = self.page.locator(send_sel).first
                if maybe_btn.is_visible():
                    maybe_btn.click(timeout=1000)

            return True
        except TimeoutError as exc:
            logging.error("Таймаут при отправке сообщения: %s", exc)
            return False
        except Error as exc:
            logging.error("Ошибка Playwright при отправке сообщения: %s", exc)
            return False
        except Exception as exc:
            logging.exception("Неожиданная ошибка при отправке: %s", exc)
            return False

    @staticmethod
    def _first_existing_selector(page: Page, selectors: List[str]) -> Optional[str]:
        for sel in selectors:
            try:
                if page.locator(sel).count() > 0:
                    return sel
            except Exception:
                continue
        return None


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Наблюдатель за чатами Avito: находит https://-ссылки в новых входящих и переотправляет их."
    )
    parser.add_argument(
        "--cdp-url",
        default=os.getenv("AVITO_CDP_URL", "http://127.0.0.1:9222"),
        help="CDP endpoint уже запущенного Chrome (по умолчанию AVITO_CDP_URL или http://127.0.0.1:9222)",
    )
    parser.add_argument(
        "--chats-url-substring",
        default="avito.ru/messenger",
        help="Подстрока URL для выбора вкладки с чатами",
    )
    parser.add_argument("--dry-run", action="store_true", help="Не отправлять сообщения, только логировать")
    parser.add_argument("--headless-fallback", action="store_true", help="Если CDP недоступен, запускать headless Chromium")
    parser.add_argument("--verbose", action="store_true", help="Подробный лог")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose)

    watcher = AvitoLinkWatcher(
        cdp_url=args.cdp_url,
        chats_url_substring=args.chats_url_substring,
        dry_run=args.dry_run,
        headless_fallback=args.headless_fallback,
    )

    def _handle_signal(signum, _frame):
        logging.info("Получен сигнал %s, завершаем watcher...", signum)
        watcher.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        watcher.run_forever()
        return 0
    except KeyboardInterrupt:
        logging.info("Остановка по Ctrl+C")
        return 0
    except Exception as exc:
        logging.exception("Фатальная ошибка: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
