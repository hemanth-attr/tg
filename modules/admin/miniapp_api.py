import asyncio
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import parse_qsl

from flask import request, jsonify, Response
from telegram import (
    Bot,
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
    MenuButtonWebApp,
    ReplyParameters,
    ReactionTypeEmoji,
)
from telegram.ext import ContextTypes
from telegram.error import TelegramError

import database as db
from config import TOKEN, ADMIN_USER_IDS, WEBHOOK_URL

logger = logging.getLogger(__name__)


def _get_miniapp_url() -> str | None:
    if not WEBHOOK_URL:
        return None
    return f"{WEBHOOK_URL.rstrip('/')}/miniapp"


def verify_admin_init_data(init_data: str) -> dict | None:
    """Validates Telegram WebApp initData HMAC-SHA256 signature and checks ADMIN_USER_IDS."""
    if not init_data or not TOKEN or not ADMIN_USER_IDS:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(parsed.get("auth_date", "0"))
        if abs(time.time() - auth_date) > 86400:  # 24-hour window
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user = json.loads(parsed.get("user", "{}"))
        if int(user.get("id", 0)) not in ADMIN_USER_IDS:
            return None
        return user
    except Exception as e:
        logger.warning("Mini App auth rejected: %s", e)
        return None


async def setup_admin_menu_buttons(bot: Bot):
    """
    Sets a permanent 'Inbox' WebApp menu button ONLY in private chats with ADMIN_USER_IDS.
    Regular users never see this button.
    """
    miniapp_url = _get_miniapp_url()
    if not miniapp_url or not ADMIN_USER_IDS:
        return

    menu_btn = MenuButtonWebApp(text="Inbox", web_app=WebAppInfo(url=miniapp_url))
    for admin_id in ADMIN_USER_IDS:
        try:
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=menu_btn)
            logger.info("Set private Inbox menu button for admin %s.", admin_id)
        except TelegramError as e:
            logger.warning(
                "Could not set menu button for admin %s (send /start to the bot first): %s",
                admin_id,
                e,
            )


async def inbox_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Backup /inbox command in private chat for ADMIN_USER_IDS only."""
    user = update.effective_user
    if not user or user.id not in ADMIN_USER_IDS:
        return

    miniapp_url = _get_miniapp_url()
    if not miniapp_url:
        await update.message.reply_text("❌ WEBHOOK_URL is not configured.")
        return

    # Refresh the private menu button automatically when admin runs /inbox
    try:
        await context.bot.set_chat_menu_button(
            chat_id=user.id,
            menu_button=MenuButtonWebApp(text="Inbox", web_app=WebAppInfo(url=miniapp_url)),
        )
    except TelegramError:
        pass

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Open Group Inbox", web_app=WebAppInfo(url=miniapp_url))]
    ])
    await update.message.reply_text(
        "Tap below (or use the permanent **Inbox** button next to your text bar):",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


def register_miniapp_routes(flask_app, ptb_app, main_loop: asyncio.AbstractEventLoop):
    """Attaches the Mini App page and authenticated JSON API endpoints to Flask."""

    def run_async(coro):
        return asyncio.run_coroutine_threadsafe(coro, main_loop).result(timeout=15)

    def require_admin():
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        return verify_admin_init_data(init_data)

    @flask_app.route("/miniapp", methods=["GET"])
    def serve_miniapp():
        return Response(MINIAPP_HTML, mimetype="text/html")

    @flask_app.route("/api/groups", methods=["GET"])
    def api_groups():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        rows = run_async(db.get_recent_groups())
        groups = [
            {
                "chat_id": r["chat_id"],
                "chat_title": r["chat_title"] or str(r["chat_id"]),
                "msg_count": r["msg_count"],
            }
            for r in rows
        ]
        return jsonify({"groups": groups})

    @flask_app.route("/api/messages", methods=["GET"])
    def api_messages():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        try:
            chat_id = int(request.args.get("chat_id", ""))
        except ValueError:
            return jsonify({"error": "Invalid chat_id"}), 400

        rows = run_async(db.get_recent_group_messages(chat_id, limit=80))
        messages = [
            {
                "msg_id": r["msg_id"],
                "user_id": r["user_id"],
                "sender_name": r["sender_name"] or "User",
                "username": r["username"] or "",
                "text": r["text"] or "",
                "media_type": r["media_type"] or "",
                "reply_to_msg_id": r["reply_to_msg_id"],
                "reply_to_preview": r["reply_to_preview"] or "",
                "is_bot": bool(r["is_bot"]),
                "time": r["created_at"].strftime("%H:%M") if r["created_at"] else "",
            }
            for r in rows
        ]
        return jsonify({"messages": messages})

    @flask_app.route("/api/reply", methods=["POST"])
    def api_reply():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        chat_title = data.get("chat_title", "")
        text = (data.get("text") or "").strip()
        reply_to_msg_id = data.get("reply_to_msg_id")
        reply_to_preview = data.get("reply_to_preview") or None

        if not chat_id or not text:
            return jsonify({"error": "Missing chat_id or text"}), 400

        async def _send():
            kwargs = {"chat_id": int(chat_id), "text": text}
            if reply_to_msg_id:
                kwargs["reply_parameters"] = ReplyParameters(
                    message_id=int(reply_to_msg_id),
                    allow_sending_without_reply=True,
                )
            sent = await ptb_app.bot.send_message(**kwargs)
            await db.save_group_message(
                chat_id=int(chat_id),
                chat_title=chat_title,
                msg_id=sent.message_id,
                user_id=ptb_app.bot.id,
                sender_name="Bot (You)",
                username=ptb_app.bot.username,
                text=text,
                reply_to_msg_id=int(reply_to_msg_id) if reply_to_msg_id else None,
                reply_to_preview=reply_to_preview,
                is_bot=True,
            )
            return sent.message_id

        try:
            sent_id = run_async(_send())
            return jsonify({"ok": True, "msg_id": sent_id})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error("Mini App reply error: %s", e)
            return jsonify({"error": "Failed to send message"}), 500

    @flask_app.route("/api/edit", methods=["POST"])
    def api_edit():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        msg_id = data.get("msg_id")
        new_text = (data.get("text") or "").strip()
        if not chat_id or not msg_id or not new_text:
            return jsonify({"error": "Missing parameters"}), 400

        async def _edit():
            await ptb_app.bot.edit_message_text(
                chat_id=int(chat_id), message_id=int(msg_id), text=new_text
            )
            await db.update_logged_message_text(int(chat_id), int(msg_id), new_text)

        try:
            run_async(_edit())
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/react", methods=["POST"])
    def api_react():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        msg_id = data.get("msg_id")
        emoji = data.get("emoji", "👍")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400

        try:
            run_async(
                ptb_app.bot.set_message_reaction(
                    chat_id=int(chat_id),
                    message_id=int(msg_id),
                    reaction=[ReactionTypeEmoji(emoji=emoji)],
                )
            )
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/pin", methods=["POST"])
    def api_pin():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        msg_id = data.get("msg_id")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400

        try:
            run_async(ptb_app.bot.pin_chat_message(chat_id=int(chat_id), message_id=int(msg_id)))
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/delete", methods=["POST"])
    def api_delete():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        msg_id = data.get("msg_id")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400

        async def _del():
            await ptb_app.bot.delete_message(chat_id=int(chat_id), message_id=int(msg_id))
            await db.delete_logged_message(int(chat_id), int(msg_id))

        try:
            run_async(_del())
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400


MINIAPP_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
<title>Group Inbox</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {
    --bg: var(--tg-theme-bg-color, #ffffff);
    --sec-bg: var(--tg-theme-secondary-bg-color, #f4f4f5);
    --text: var(--tg-theme-text-color, #18181b);
    --hint: var(--tg-theme-hint-color, #71717a);
    --btn: var(--tg-theme-button-color, #2563eb);
    --btn-text: var(--tg-theme-button-text-color, #ffffff);
    --border: rgba(128, 128, 128, 0.22);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  html, body { height: 100%; background: var(--bg); color: var(--text); overflow: hidden; }
  body { display: flex; flex-direction: column; }

  header {
    display: flex; align-items: center; gap: 8px;
    padding: 10px 12px; background: var(--sec-bg); border-bottom: 1px solid var(--border);
  }
  select {
    flex: 1; padding: 9px 10px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 14px; font-weight: 600;
  }
  .icon-btn {
    padding: 9px 12px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 14px; cursor: pointer;
  }

  #messages {
    flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px;
  }
  .empty { text-align: center; color: var(--hint); margin-top: 48px; font-size: 14px; line-height: 1.5; padding: 0 20px; }

  .msg {
    max-width: 88%; padding: 9px 12px; border-radius: 14px;
    background: var(--sec-bg); cursor: pointer; border: 2px solid transparent;
    transition: border-color 0.12s;
  }
  .msg.bot { align-self: flex-end; background: var(--btn); color: var(--btn-text); }
  .msg.selected { border-color: var(--btn); }
  .msg.bot.selected { border-color: var(--text); }

  .meta { display: flex; justify-content: space-between; gap: 12px; font-size: 12px; color: var(--hint); margin-bottom: 3px; }
  .msg.bot .meta { color: rgba(255, 255, 255, 0.78); }
  .sender { font-weight: 600; color: var(--text); }
  .msg.bot .sender { color: var(--btn-text); }

  .reply-quote {
    font-size: 12px; padding: 4px 8px; margin-bottom: 5px; border-radius: 6px;
    border-left: 3px solid var(--btn); background: rgba(128, 128, 128, 0.12);
    color: var(--hint); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .msg.bot .reply-quote {
    border-left-color: rgba(255, 255, 255, 0.8);
    background: rgba(255, 255, 255, 0.16);
    color: rgba(255, 255, 255, 0.9);
  }

  .badge {
    display: inline-block; font-size: 11px; padding: 2px 6px;
    border-radius: 6px; background: var(--border); margin-bottom: 4px;
  }
  .body { font-size: 14px; line-height: 1.42; white-space: pre-wrap; word-break: break-word; }

  #actionBar {
    display: none; flex-direction: column; gap: 6px;
    padding: 8px 12px; background: var(--sec-bg); border-top: 1px solid var(--border); font-size: 13px;
  }
  #actionBar.show { display: flex; }
  .bar-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .reply-preview { flex: 1; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; font-weight: 500; }
  .quick-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .qa-btn {
    border: 1px solid var(--border); background: var(--bg); color: var(--text);
    border-radius: 8px; padding: 5px 9px; font-size: 13px; cursor: pointer;
  }
  .qa-btn.danger { color: #dc2626; }

  footer {
    display: flex; gap: 8px; padding: 10px 12px; background: var(--bg); border-top: 1px solid var(--border);
  }
  textarea {
    flex: 1; resize: none; height: 42px; max-height: 120px; padding: 10px 12px;
    border-radius: 12px; border: 1px solid var(--border); background: var(--sec-bg);
    color: var(--text); font-size: 14px; outline: none;
  }
  #sendBtn {
    padding: 0 16px; border-radius: 12px; border: none;
    background: var(--btn); color: var(--btn-text); font-weight: 600; font-size: 14px; cursor: pointer;
  }
  #sendBtn:disabled { opacity: 0.5; }
</style>
</head>
<body>
  <header>
    <select id="groupSelect"><option value="">Loading groups...</option></select>
    <button class="icon-btn" id="refreshBtn" title="Refresh">↻</button>
  </header>

  <main id="messages"><div class="empty">Loading messages...</div></main>

  <div id="actionBar">
    <div class="bar-top">
      <div class="reply-preview" id="replyPreview"></div>
      <button class="qa-btn" onclick="clearSelection()">✕</button>
    </div>
    <div class="quick-actions">
      <button class="qa-btn" onclick="quickReact('👍')">👍</button>
      <button class="qa-btn" onclick="quickReact('🔥')">🔥</button>
      <button class="qa-btn" onclick="quickReact('❤️')">❤️</button>
      <button class="qa-btn" onclick="quickReact('😂')">😂</button>
      <button class="qa-btn" id="editBtn" style="display:none" onclick="startEditMode()">✏️ Edit</button>
      <button class="qa-btn" onclick="quickPin()">📌 Pin</button>
      <button class="qa-btn danger" onclick="quickDelete()">🗑 Del</button>
    </div>
  </div>

  <footer>
    <textarea id="replyInput" placeholder="Tap a message to reply, or type to post..."></textarea>
    <button id="sendBtn">Send</button>
  </footer>

<script>
  const tg = window.Telegram.WebApp;
  tg.ready();
  tg.expand();

  const headers = {
    "Content-Type": "application/json",
    "X-Telegram-Init-Data": tg.initData || ""
  };

  let groups = [];
  let activeChatId = null;
  let activeChatTitle = "";
  let selectedMsg = null;
  let editMode = false;
  let lastRenderedSignature = "";

  const groupSelect = document.getElementById("groupSelect");
  const messagesEl = document.getElementById("messages");
  const actionBar = document.getElementById("actionBar");
  const replyPreview = document.getElementById("replyPreview");
  const editBtn = document.getElementById("editBtn");
  const replyInput = document.getElementById("replyInput");
  const sendBtn = document.getElementById("sendBtn");

  function esc(str) {
    return String(str || "").replace(/[&<>"']/g, c => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  function isNearBottom() {
    return (messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight) < 80;
  }

  async function loadGroups() {
    const res = await fetch("/api/groups", { headers });
    if (!res.ok) {
      groupSelect.innerHTML = '<option value="">Restricted</option>';
      messagesEl.innerHTML = '<div class="empty">Access restricted.<br/>Open inside Telegram as an authorized admin (ADMIN_IDS).</div>';
      return;
    }
    const data = await res.json();
    groups = data.groups || [];
    if (!groups.length) {
      groupSelect.innerHTML = '<option value="">No groups logged yet</option>';
      messagesEl.innerHTML = '<div class="empty">No group messages yet.<br/>Send a message in your group and tap ↻.</div>';
      return;
    }
    groupSelect.innerHTML = groups.map(g =>
      `<option value="${g.chat_id}">${esc(g.chat_title)} (${g.msg_count})</option>`
    ).join("");
    activeChatId = groups[0].chat_id;
    activeChatTitle = groups[0].chat_title;
    await loadMessages(true);
  }

  async function loadMessages(forceScroll = false) {
    if (!activeChatId) return;
    const shouldStick = forceScroll || isNearBottom();

    const res = await fetch(`/api/messages?chat_id=${activeChatId}`, { headers });
    if (!res.ok) return;
    const data = await res.json();
    const list = data.messages || [];

    const sig = JSON.stringify(list.map(m => [m.msg_id, m.text])) + ":" + (selectedMsg ? selectedMsg.msg_id : "");
    if (!forceScroll && sig === lastRenderedSignature) return;
    lastRenderedSignature = sig;

    if (!list.length) {
      messagesEl.innerHTML = '<div class="empty">No messages yet.</div>';
      return;
    }

    messagesEl.innerHTML = list.map(m => {
      const sel = selectedMsg && selectedMsg.msg_id === m.msg_id ? " selected" : "";
      const botCls = m.is_bot ? " bot" : "";
      const quote = m.reply_to_preview ? `<div class="reply-quote">↪ ${esc(m.reply_to_preview)}</div>` : "";
      const media = m.media_type ? `<div class="badge">[${esc(m.media_type)}]</div>` : "";
      return `
        <div class="msg${botCls}${sel}"
             data-id="${m.msg_id}"
             data-sender="${esc(m.sender_name)}"
             data-text="${esc(m.text)}"
             data-media="${esc(m.media_type)}"
             data-bot="${m.is_bot ? '1' : '0'}">
          <div class="meta">
            <span class="sender">${esc(m.sender_name)}${m.username ? " @" + esc(m.username) : ""}</span>
            <span>${esc(m.time)}</span>
          </div>
          ${quote}
          ${media}
          <div class="body">${esc(m.text)}</div>
        </div>
      `;
    }).join("");

    document.querySelectorAll(".msg").forEach(el => {
      el.addEventListener("click", () => {
        const msgId = Number(el.dataset.id);
        if (selectedMsg && selectedMsg.msg_id === msgId) {
          clearSelection();
        } else {
          const previewText = el.dataset.text || (el.dataset.media ? `[${el.dataset.media}]` : "[Message]");
          selectedMsg = {
            msg_id: msgId,
            sender: el.dataset.sender,
            text: el.dataset.text,
            preview: `${el.dataset.sender}: ${previewText}`.slice(0, 75),
            is_bot: el.dataset.bot === "1"
          };
          editMode = false;
          sendBtn.textContent = "Send";
          document.querySelectorAll(".msg").forEach(x => x.classList.remove("selected"));
          el.classList.add("selected");
          replyPreview.textContent = `↩️ ${selectedMsg.preview}`;
          editBtn.style.display = selectedMsg.is_bot ? "inline-block" : "none";
          actionBar.classList.add("show");
          replyInput.focus();
        }
      });
    });

    if (shouldStick) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function startEditMode() {
    if (!selectedMsg || !selectedMsg.is_bot) return;
    editMode = true;
    replyInput.value = selectedMsg.text || "";
    replyPreview.textContent = `✏️ Editing bot message #${selectedMsg.msg_id}`;
    sendBtn.textContent = "Save";
    replyInput.focus();
  }

  function clearSelection() {
    selectedMsg = null;
    editMode = false;
    sendBtn.textContent = "Send";
    editBtn.style.display = "none";
    actionBar.classList.remove("show");
    document.querySelectorAll(".msg").forEach(x => x.classList.remove("selected"));
  }

  async function submitAction() {
    const text = replyInput.value.trim();
    if (!text || !activeChatId) return;
    sendBtn.disabled = true;
    try {
      let res;
      if (editMode && selectedMsg) {
        res = await fetch("/api/edit", {
          method: "POST",
          headers,
          body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id, text })
        });
      } else {
        res = await fetch("/api/reply", {
          method: "POST",
          headers,
          body: JSON.stringify({
            chat_id: activeChatId,
            chat_title: activeChatTitle,
            text,
            reply_to_msg_id: selectedMsg ? selectedMsg.msg_id : null,
            reply_to_preview: selectedMsg ? selectedMsg.preview : null
          })
        });
      }
      const out = await res.json();
      if (!res.ok) {
        tg.showAlert("Failed: " + (out.error || "Unknown error"));
      } else {
        tg.HapticFeedback?.impactOccurred("light");
        replyInput.value = "";
        clearSelection();
        lastRenderedSignature = "";
        await loadMessages(true);
      }
    } finally {
      sendBtn.disabled = false;
    }
  }

  async function quickReact(emoji) {
    if (!selectedMsg || !activeChatId) return;
    const res = await fetch("/api/react", {
      method: "POST",
      headers,
      body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id, emoji })
    });
    if (res.ok) {
      tg.HapticFeedback?.notificationOccurred("success");
      clearSelection();
    } else {
      const out = await res.json();
      tg.showAlert("React failed: " + (out.error || "Error"));
    }
  }

  async function quickPin() {
    if (!selectedMsg || !activeChatId) return;
    const res = await fetch("/api/pin", {
      method: "POST",
      headers,
      body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id })
    });
    if (res.ok) {
      tg.HapticFeedback?.notificationOccurred("success");
      tg.showAlert("Message pinned.");
      clearSelection();
    } else {
      const out = await res.json();
      tg.showAlert("Pin failed: " + (out.error || "Error"));
    }
  }

  async function quickDelete() {
    if (!selectedMsg || !activeChatId) return;
    const res = await fetch("/api/delete", {
      method: "POST",
      headers,
      body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id })
    });
    if (res.ok) {
      tg.HapticFeedback?.notificationOccurred("warning");
      clearSelection();
      lastRenderedSignature = "";
      await loadMessages(false);
    } else {
      const out = await res.json();
      tg.showAlert("Delete failed: " + (out.error || "Error"));
    }
  }

  groupSelect.addEventListener("change", () => {
    activeChatId = Number(groupSelect.value);
    const found = groups.find(g => g.chat_id === activeChatId);
    activeChatTitle = found ? found.chat_title : "";
    clearSelection();
    lastRenderedSignature = "";
    loadMessages(true);
  });

  document.getElementById("refreshBtn").addEventListener("click", () => {
    lastRenderedSignature = "";
    loadMessages(true);
  });
  sendBtn.addEventListener("click", submitAction);

  loadGroups();
  setInterval(() => {
    if (!document.hidden && activeChatId) loadMessages(false);
  }, 4000);
</script>
</body>
</html>
"""
