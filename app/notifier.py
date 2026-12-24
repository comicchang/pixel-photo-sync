from __future__ import annotations

import html
import json
import logging
import time
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict

from app.config import Config

log = logging.getLogger("notifier")


def esc(text: object) -> str:
    """HTML-escape dynamic strings (filenames, exceptions) for Telegram parse_mode=HTML."""
    return html.escape(str(text), quote=False)


def _read_syncthing_secrets(cfg: Config) -> list[str]:
    secrets: list[str] = []
    xml_path = cfg.syncthing_config_xml
    if xml_path.exists():
        try:
            gui = ET.parse(str(xml_path)).getroot().find("gui")
            if gui is not None:
                for tag in ("apikey", "password"):
                    el = gui.find(tag)
                    if el is not None and el.text and len(el.text.strip()) >= 6:
                        secrets.append(el.text.strip())
        except Exception:
            pass
    return secrets


class TelegramNotifier:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._last_sent: Dict[str, float] = {}

    def _scrub_secrets(self, text: str) -> str:
        scrubbed = text
        for acc in self.cfg.accounts:
            pin = acc.get_pin()
            if pin and len(pin) >= 4:
                for variant in (pin, esc(pin)):
                    if variant in scrubbed:
                        scrubbed = scrubbed.replace(variant, "[REDACTED_PIN]")
        for secret in _read_syncthing_secrets(self.cfg):
            for variant in (secret, esc(secret)):
                if variant in scrubbed:
                    scrubbed = scrubbed.replace(variant, "[REDACTED_SECRET]")
        return scrubbed

    def send(self, text: str, dedup_key: str = "", cooldown_sec: int = 1800) -> bool:
        if not self.cfg.tg_enabled or not self.cfg.tg_relay_url:
            return False
        now = time.monotonic()
        if dedup_key:
            prev = self._last_sent.get(dedup_key, 0.0)
            if prev > 0.0 and (now - prev) < cooldown_sec:
                log.debug("TG suppressed by cooldown (%s)", dedup_key)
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
                        self._last_sent[dedup_key] = now
                    return True
                log.warning("TG relay HTTP %s (dedup=%s not suppressed)", resp.status, dedup_key)
                return False
        except Exception as exc:
            log.warning("TG relay send failed (dedup=%s not suppressed): %s", dedup_key, exc)
            return False
