from __future__ import annotations

import html
import json
import logging
import time
import urllib.request
from typing import Any, Dict

from app.config import Config

log = logging.getLogger("notifier")

_KV_DEDUP_PREFIX = "tg_dedup:"


def esc(text: object) -> str:
    """HTML-escape dynamic strings (filenames, exceptions) for Telegram parse_mode=HTML."""
    return html.escape(str(text), quote=False)


class TelegramNotifier:
    def __init__(self, cfg: Config, db: Any | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self._last_sent: Dict[str, float] = {}

    def _get_last_sent(self, dedup_key: str) -> float:
        if self.db is not None:
            try:
                raw = self.db.get_kv(f"{_KV_DEDUP_PREFIX}{dedup_key}", "")
                if raw:
                    return float(raw)
            except Exception as exc:  # noqa: BLE001
                log.debug("Failed to read persistent TG dedup (%s): %s", dedup_key, exc)
        return self._last_sent.get(dedup_key, 0.0)

    def _record_sent(self, dedup_key: str, ts: float) -> None:
        self._last_sent[dedup_key] = ts
        if self.db is not None:
            try:
                self.db.set_kv(f"{_KV_DEDUP_PREFIX}{dedup_key}", f"{ts:.3f}")
            except Exception as exc:  # noqa: BLE001
                log.debug("Failed to persist TG dedup (%s): %s", dedup_key, exc)

    def _scrub_secrets(self, text: str) -> str:
        scrubbed = text
        for acc in self.cfg.accounts:
            pin = acc.get_pin()
            if pin and len(pin) >= 4:
                for variant in (pin, esc(pin)):
                    if variant in scrubbed:
                        scrubbed = scrubbed.replace(variant, "[REDACTED_PIN]")
        if self.cfg.api_token and len(self.cfg.api_token) >= 8:
            for variant in (self.cfg.api_token, esc(self.cfg.api_token)):
                if variant in scrubbed:
                    scrubbed = scrubbed.replace(variant, "[REDACTED_TOKEN]")
        return scrubbed

    def send(self, text: str, dedup_key: str = "", cooldown_sec: int = 1800) -> bool:
        if not self.cfg.tg_enabled or not self.cfg.tg_relay_url:
            return False
        now = time.time() if self.db is not None else time.monotonic()
        if dedup_key and cooldown_sec > 0:
            prev = self._get_last_sent(dedup_key)
            if prev > 0.0 and 0.0 <= (now - prev) < cooldown_sec:
                log.debug("TG suppressed by cooldown (%s, age=%.0fs/%ds)", dedup_key, now - prev, cooldown_sec)
                return False

        safe_text = self._scrub_secrets(text)
        payload = {
            "text": safe_text,
            "message_thread_id": self.cfg.tg_thread_id,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.cfg.tg_relay_url,
            data=data,
            headers={"Content-Type": "application/json", "X-Relay-Queue": "1"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    if dedup_key:
                        self._record_sent(dedup_key, now)
                    return True
                log.warning("TG relay HTTP %s (dedup=%s not suppressed)", resp.status, dedup_key)
                return False
        except Exception as exc:
            log.warning("TG relay send failed (dedup=%s not suppressed): %s", dedup_key, exc)
            return False
