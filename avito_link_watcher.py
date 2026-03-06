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
    "message_item": [
        "[data-marker='chat/message']",
        "[data-marker='message']",
        "[data-testid='chat-message']",
    ],
    "message_text": [
        "[data-marker='chat/message/text']",
        "[data-marker='message/text']",
        "[data-testid='chat-message-text']",
    ],
    "message_outgoing": [
        "[data-marker='chat/message/out']",
        "[data-direction='outgoing']",
        "[data-is-outgoing='true']",
        "[aria-label*='Вы']",
    ],
    "message_incoming": [
        "[data-marker='chat/message/in']",
        "[data-direction='incoming']",
        "[data-is-outgoing='false']",
    ],
    "chat_input": [
        "textarea[data-marker='chat/input']",
        "[contenteditable='true'][role='textbox']",
    ],
    "chat_send_button": [
        "button[data-marker='chat/send']",
        "button[type='submit']",
        "button[aria-label*='Отправ']",
    ],
    "chat_list_item": [
        "[data-marker='chat-list/item']",
        "[data-testid='chat-list-item']",
        "a[href*='/messenger/']",
    ],
    "chat_unread_badge": [
        "[data-marker='chat-list/unread']",
        "[data-testid='chat-unread-badge']",
        "[aria-label*='непрочит']",
    ],
}

# Аварийные селекторы: могут давать ложные совпадения.
# По умолчанию НЕ используются. Включать только если строгие селекторы не подходят.
EMERGENCY_FALLBACK_SELECTORS: Dict[str, List[str]] = {
    "message_item": ["[class*='message']"],
    "message_text": ["a", "span", "p", "div"],
    "chat_input": ["textarea", "[contenteditable='true']"],
    "chat_list_item": ["[class*='chat-item']"],
    "chat_unread_badge": ["[class*='unread']"],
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
        allow_emergency_selectors: bool = False,
    ) -> None:
        self.cdp_url = cdp_url
        self.chats_url_substring = chats_url_substring
        self.dry_run = dry_run
        self.headless_fallback = headless_fallback
        self.allow_emergency_selectors = allow_emergency_selectors

        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

        self.processed_links: Set[IncomingLinkEvent] = set()
        self.processed_message_fingerprints: Set[Tuple[str, str]] = set()
        self.recently_sent_urls: Set[Tuple[str, str]] = set()  # (chat_key, url)
        self.warned_fallback_keys: Set[str] = set()

        self.running = True

    def run_forever(self) -> None:
        with sync_playwright() as p:
            self._connect_browser(p)
            assert self.page is not None

            self._install_binding_and_observer(self.page)
            logging.info("Watcher запущен. Ожидание новых событий...")

            # Таймер только держит процесс живым; сканирования DOM здесь нет.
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
        self.context = contexts[0] if contexts else self.browser.new_context()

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

    def _merged_selectors(self) -> Dict[str, List[str]]:
        merged: Dict[str, List[str]] = {}
        for key, strict_values in SELECTORS.items():
            merged[key] = list(strict_values)
            if self.allow_emergency_selectors and key in EMERGENCY_FALLBACK_SELECTORS:
                merged[key].extend(EMERGENCY_FALLBACK_SELECTORS[key])
        return merged

    def _install_binding_and_observer(self, page: Page) -> None:
        def handle_dom_event(_source, payload):
            try:
                event_type = payload.get("type")
                if event_type == "new_message":
                    self._on_new_message(payload)
                elif event_type == "new_unread_chat":
                    self._on_new_unread_chat(payload.get("payload", {}))
            except Exception as exc:
                logging.exception("Ошибка обработки DOM-события: %s", exc)

        page.expose_binding("__avitoWatcherEvent", handle_dom_event)

        observer_js = """
        (() => {
          const SELECTORS = JSON.parse(document.documentElement.getAttribute('data-avito-selectors'));

          const allMatches = (arr, root=document) => {
            const out = [];
            for (const s of arr || []) {
              out.push(...root.querySelectorAll(s));
            }
            return out;
          };

          const nearestMessage = (node) => {
            if (!(node instanceof Element)) return null;
            for (const s of SELECTORS.message_item || []) {
              if (node.matches(s)) return node;
              const found = node.querySelector(s);
              if (found) return found;
            }
            return null;
          };

          const getDirection = (msgEl) => {
            let isOutgoing = false;
            let isIncoming = false;

            for (const sel of (SELECTORS.message_outgoing || [])) {
              if (msgEl.matches(sel) || msgEl.querySelector(sel)) {
                isOutgoing = true;
                break;
              }
            }
            for (const sel of (SELECTORS.message_incoming || [])) {
              if (msgEl.matches(sel) || msgEl.querySelector(sel)) {
                isIncoming = true;
                break;
              }
            }
            return { isOutgoing, isIncoming };
          };

          const extractMessageData = (msgEl) => {
            let text = '';
            const textCandidates = allMatches(SELECTORS.message_text, msgEl);
            if (textCandidates.length) {
              text = textCandidates
                .map(e => (e.innerText || e.textContent || '').trim())
                .filter(Boolean)
                .join(' ')
                .trim();
            }
            if (!text) {
              text = (msgEl.innerText || msgEl.textContent || '').trim();
            }

            const { isOutgoing, isIncoming } = getDirection(msgEl);
            const messageId = msgEl.getAttribute('data-message-id') || msgEl.getAttribute('data-id') || msgEl.id || '';
            const chatKey = (location.pathname + location.search) || 'unknown-chat';
            return { text, isOutgoing, isIncoming, messageId, chatKey };
          };

          const seenMessages = new WeakSet();
          const seenUnreadBadges = new WeakSet();

          const processAddedNode = (node) => {
            if (!(node instanceof Element)) return;

            const msgEl = nearestMessage(node);
            if (msgEl && !seenMessages.has(msgEl)) {
              seenMessages.add(msgEl);
              const data = extractMessageData(msgEl);
              if (data.text) {
                window.__avitoWatcherEvent({ type: 'new_message', payload: data });
              }
            }

            const unreadBadges = allMatches(SELECTORS.chat_unread_badge, node);
            for (const badge of unreadBadges) {
              if (seenUnreadBadges.has(badge)) continue;
              seenUnreadBadges.add(badge);

              const chatItem = badge.closest((SELECTORS.chat_list_item || []).join(','));
              if (!chatItem) continue;
              const chatHref = chatItem.getAttribute('href') || chatItem.querySelector('a[href]')?.getAttribute('href') || '';
              const chatKey = chatHref || chatItem.getAttribute('data-chat-id') || chatItem.id || '';
              if (chatKey) {
                window.__avitoWatcherEvent({ type: 'new_unread_chat', payload: { chatKey } });
              }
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

        page.evaluate(
            "(selectors) => document.documentElement.setAttribute('data-avito-selectors', JSON.stringify(selectors))",
            self._merged_selectors(),
        )
        page.evaluate(observer_js)

    def _on_new_unread_chat(self, payload: Dict) -> None:
        assert self.page is not None
        chat_key = (payload.get("chatKey") or "").strip()
        if not chat_key:
            return

        logging.info("Новый непрочитанный чат обнаружен: %s", chat_key)
        if self._open_chat(chat_key):
            scanned = self._scan_last_message_in_current_chat()
            if scanned:
                self._on_new_message({"payload": scanned})

    def _open_chat(self, chat_key: str) -> bool:
        assert self.page is not None

        try:
            normalized_key = chat_key if chat_key.startswith("http") else f"https://www.avito.ru{chat_key}" if chat_key.startswith("/") else chat_key
            href_path = ""
            if normalized_key.startswith("http"):
                try:
                    href_path = re.sub(r"^https?://[^/]+", "", normalized_key)
                except Exception:
                    href_path = ""

            candidate_selectors = [
                f"a[href='{chat_key}']",
                f"a[href='{href_path}']" if href_path else "",
                f"a[href*='{href_path}']" if href_path else "",
                f"[data-chat-id='{chat_key}']",
            ]
            for selector in candidate_selectors:
                if not selector:
                    continue
                locator = self.page.locator(selector)
                if locator.count() > 0:
                    locator.first.click(timeout=3000)
                    self.page.wait_for_timeout(250)
                    logging.info("Переключение в чат выполнено: %s", chat_key)
                    return True

            logging.warning("Не удалось найти элемент чата для key=%s", chat_key)
            return False
        except Exception as exc:
            logging.error("Ошибка переключения чата %s: %s", chat_key, exc)
            return False

    def _scan_last_message_in_current_chat(self) -> Optional[Dict]:
        assert self.page is not None
        try:
            selectors = self._merged_selectors()
            result = self.page.evaluate(
                """
                (S) => {
                  const findLast = () => {
                    for (const sel of (S.message_item || [])) {
                      const nodes = document.querySelectorAll(sel);
                      if (nodes.length) return nodes[nodes.length - 1];
                    }
                    return null;
                  };

                  const last = findLast();
                  if (!last) return null;

                  let text = '';
                  for (const sel of (S.message_text || [])) {
                    const nodes = last.querySelectorAll(sel);
                    if (nodes.length) {
                      text = Array.from(nodes)
                        .map(n => (n.innerText || n.textContent || '').trim())
                        .filter(Boolean)
                        .join(' ')
                        .trim();
                      if (text) break;
                    }
                  }
                  if (!text) text = (last.innerText || last.textContent || '').trim();

                  let isOutgoing = false;
                  let isIncoming = false;
                  for (const sel of (S.message_outgoing || [])) {
                    if (last.matches(sel) || last.querySelector(sel)) { isOutgoing = true; break; }
                  }
                  for (const sel of (S.message_incoming || [])) {
                    if (last.matches(sel) || last.querySelector(sel)) { isIncoming = true; break; }
                  }

                  return {
                    text,
                    isOutgoing,
                    isIncoming,
                    messageId: last.getAttribute('data-message-id') || last.getAttribute('data-id') || last.id || '',
                    chatKey: (location.pathname + location.search) || 'unknown-chat',
                  };
                }
                """,
                selectors,
            )
            return result
        except Exception as exc:
            logging.error("Ошибка сканирования последнего сообщения чата: %s", exc)
            return None

    def _on_new_message(self, envelope: Dict) -> None:
        payload = envelope.get("payload", {}) if "payload" in envelope else envelope
        text = (payload.get("text") or "").strip()
        is_outgoing = bool(payload.get("isOutgoing"))
        is_incoming = bool(payload.get("isIncoming"))
        chat_key = (payload.get("chatKey") or "unknown-chat").strip()
        message_id = (payload.get("messageId") or "").strip()

        if not text:
            return

        msg_fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if (chat_key, msg_fingerprint) in self.processed_message_fingerprints:
            return
        self.processed_message_fingerprints.add((chat_key, msg_fingerprint))

        logging.info("Новое сообщение: chat=%s incoming=%s outgoing=%s text=%r", chat_key, is_incoming, is_outgoing, text[:200])

        # Надежное подавление цикла: исходящие сообщения никогда не обрабатываем.
        if is_outgoing:
            return

        urls = HTTPS_URL_RE.findall(text)
        if not urls:
            return

        # Доп. защита: если направление не удалось определить, но текст совпадает с тем,
        # что скрипт недавно отправлял в этом чате — пропускаем как возможное свое.
        if not is_incoming:
            if all((chat_key, u) in self.recently_sent_urls for u in urls):
                logging.info("Сообщение похоже на собственную отправку, пропускаем: chat=%s", chat_key)
                return

        for url in urls:
            event = IncomingLinkEvent(chat_key=chat_key, message_key=message_id or msg_fingerprint, url=url)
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
                self.recently_sent_urls.add((chat_key, url))
                logging.info("Ссылка отправлена: %s", url)
            else:
                logging.error("Не удалось отправить ссылку: %s", url)

    def _send_message_to_current_chat(self, text: str) -> bool:
        assert self.page is not None

        try:
            input_selector = self._first_existing_selector(self.page, "chat_input")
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

            self.page.wait_for_timeout(350)
            send_sel = self._first_existing_selector(self.page, "chat_send_button")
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

    def _first_existing_selector(self, page: Page, key: str) -> Optional[str]:
        selectors = list(SELECTORS.get(key, []))
        fallback = EMERGENCY_FALLBACK_SELECTORS.get(key, []) if self.allow_emergency_selectors else []

        for sel in selectors + list(fallback):
            try:
                if page.locator(sel).count() > 0:
                    if sel in fallback and key not in self.warned_fallback_keys:
                        logging.warning("Используется аварийный fallback-селектор для '%s': %s", key, sel)
                        self.warned_fallback_keys.add(key)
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
    parser.add_argument(
        "--allow-emergency-selectors",
        action="store_true",
        help="Разрешить широкие fallback-селекторы (риск ложных срабатываний)",
    )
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
        allow_emergency_selectors=args.allow_emergency_selectors,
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
