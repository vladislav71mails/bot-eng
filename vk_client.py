import time
import httpx
import json


class VkWorkspaceBot:
    def __init__(self, token: str, api_url_base: str):
        self.token = token
        self.base_url = api_url_base.rstrip("/")
        self.last_event_id = 0
        self.message_handler = None
        self.button_handler = None
        self._running = False
        # Long-poll holds the connection for pollTime seconds; other calls stay short.
        self._poll_client = httpx.Client(timeout=httpx.Timeout(connect=10.0, read=75.0, write=15.0, pool=10.0))
        self._api_client = httpx.Client(timeout=httpx.Timeout(connect=10.0, read=20.0, write=15.0, pool=10.0))

    def _get(self, method: str, params: dict | None = None, *, long_poll: bool = False) -> dict:
        q = {"token": self.token}
        if params:
            q.update(params)
        client = self._poll_client if long_poll else self._api_client
        resp = client.get(f"{self.base_url}/{method}", params=q)
        resp.raise_for_status()
        return resp.json()

    def _post(self, method: str, data: dict | None = None, files: dict | None = None) -> dict:
        params = {"token": self.token}
        # For non-file POST use data as form; API accepts both
        resp = self._api_client.post(
            f"{self.base_url}/{method}",
            params=params,
            data=data,
            files=files,
        )
        resp.raise_for_status()
        return resp.json()

    def send_text(self, chat_id: str, text: str, inline_keyboard_markup: str | None = None):
        """Send text. Prefer POST so long keyboards / text don't break on GET URL limits."""
        payload = {"chatId": chat_id, "text": text}
        if inline_keyboard_markup:
            payload["inlineKeyboardMarkup"] = inline_keyboard_markup
        try:
            return self._post("messages/sendText", data=payload)
        except Exception:
            # fallback to GET for very old endpoints
            return self._get("messages/sendText", payload)

    def send_file(self, chat_id: str, file_path: str):
        with open(file_path, "rb") as f:
            return self._post(
                "messages/sendFile",
                data={"chatId": chat_id},
                files={"file": f},
            )

    def send_voice(self, chat_id: str, file_path: str):
        """Send OGG/OPUS audio as a VK Teams voice message, not a file attachment."""
        with open(file_path, "rb") as f:
            return self._post(
                "messages/sendVoice",
                data={"chatId": chat_id},
                files={"file": f},
            )

    def delete_message(self, chat_id: str, message_id: str):
        """Delete one bot message in a VK Teams chat."""
        return self._get(
            "messages/deleteMessages",
            {"chatId": chat_id, "msgId": str(message_id)},
        )

    def answer_callback_query(self, query_id: str, text: str = "", show_alert: bool = False):
        return self._get(
            "messages/answerCallbackQuery",
            {
                "queryId": query_id,
                "text": text,
                "showAlert": "true" if show_alert else "false",
            },
        )

    def start_polling(self):
        self._running = True
        print(f"[VK] Long-polling: {self.base_url}/events/get", flush=True)
        backoff = 1
        while self._running:
            try:
                data = self._get(
                    "events/get",
                    {"lastEventId": self.last_event_id, "pollTime": 30},
                    long_poll=True,
                )
                backoff = 1
                events = data.get("events") or data.get("event") or []
                if isinstance(events, dict):
                    events = [events]
                if events:
                    print(f"[VK] received {len(events)} event(s)", flush=True)
                for ev in events:
                    ev_id = ev.get("eventId") or ev.get("id") or 0
                    try:
                        ev_id = int(ev_id)
                    except (TypeError, ValueError):
                        ev_id = 0
                    if ev_id >= self.last_event_id:
                        self.last_event_id = ev_id + 1

                    raw_type = ev.get("type") or ev.get("eventType") or ""
                    ev_type = str(raw_type).lower().replace("eventtype.", "")
                    payload = ev.get("payload") or ev.get("data") or {}

                    if ev_type in ("newmessage", "message", "new_message") and self.message_handler:
                        chat = payload.get("chat") or {}
                        chat_id = (
                            chat.get("chatId")
                            or chat.get("id")
                            or payload.get("chatId")
                            or (payload.get("from") or {}).get("userId")
                            or payload.get("fromChatId")
                        )
                        text = payload.get("text") or payload.get("message") or ""
                        if chat_id:
                            try:
                                self.message_handler(self, str(chat_id), text)
                            except Exception as e:
                                print(f"[VK] message_handler error: {e}", flush=True)

                    elif ev_type in ("callbackquery", "callback_query", "callback") and self.button_handler:
                        msg = payload.get("message") or {}
                        chat = msg.get("chat") or payload.get("chat") or {}
                        chat_id = (
                            chat.get("chatId")
                            or chat.get("id")
                            or payload.get("chatId")
                            or payload.get("fromChatId")
                        )
                        cb_data = (
                            payload.get("callbackData")
                            or payload.get("callback_data")
                            or payload.get("data")
                            or ""
                        )
                        query_id = (
                            payload.get("queryId")
                            or payload.get("query_id")
                            or payload.get("id")
                            or ""
                        )
                        if chat_id and query_id:
                            try:
                                self.button_handler(self, str(chat_id), cb_data, str(query_id))
                            except Exception as e:
                                print(f"[VK] button_handler error: {e}", flush=True)
            except httpx.TimeoutException:
                # Empty long-poll: the server held the socket and nothing arrived.
                backoff = 1
                continue
            except Exception as e:
                print(f"[VK Polling] Ошибка: {e}", flush=True)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
