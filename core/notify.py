"""Push notifications: Windows toast, email (SMTP), Telegram.

The goal is exception-handling instead of dashboard-watching: you get a
ping when a run finishes, when answers are needed, or when the platform
walls the account -- then you look, otherwise you don't.

Config (either config file):

    notify:
      toast: true                 # Windows notification, zero setup
      email:
        enabled: false
        server: smtp.gmail.com
        port: 587
        username: you@gmail.com
        password_enc: <see encrypt_password()>   # DPAPI, this PC only
        to: you@gmail.com
      telegram:
        enabled: false
        bot_token: "123:abc"
        chat_id: "12345"

Every channel is best-effort: failures are logged, never raised -- a
notification problem must never take down a run.
"""
import base64
import json
import smtplib
import subprocess
import sys
import urllib.parse
import urllib.request
from email.message import EmailMessage

DEFAULTS = {
    "toast": True,   # local Windows notification, zero setup, opt-out
    "email": {"enabled": False},
    "telegram": {"enabled": False},
}

# Events worth interrupting you for
WALL_EVENTS = ("apply_throttle", "soft_block", "captcha", "daily_limit")


def enabled(cfg: dict = None) -> bool:
    """Is any channel switched on?"""
    n = _cfg(cfg)
    return bool(n.get("toast")
                or (n["email"].get("enabled") and n["email"].get("server"))
                or (n["telegram"].get("enabled")
                    and n["telegram"].get("bot_token")))


def encrypt_password(plain: str) -> str:
    """DPAPI-encrypt a mail password for notify.email.password_enc."""
    from . import secretstore
    enc = secretstore._dpapi_protect(plain.encode("utf-8"))
    if enc is None:
        raise RuntimeError("DPAPI unavailable; store the mail password in "
                           "a real secret manager instead")
    return base64.b64encode(enc).decode("ascii")


def _decrypt_password(enc: str) -> str:
    from . import secretstore
    plain = secretstore._dpapi_unprotect(base64.b64decode(enc))
    return plain.decode("utf-8") if plain else ""


def _cfg(cfg: dict) -> dict:
    n = (cfg or {}).get("notify") or {}
    out = dict(DEFAULTS, **{k: v for k, v in n.items()})
    for key in ("email", "telegram"):
        merged = dict(DEFAULTS[key])
        merged.update(n.get(key) or {})
        out[key] = merged
    return out


# ------------------------------------------------------------- channels

def _send_toast(title: str, body: str, log) -> bool:
    if sys.platform != "win32":
        return False
    # NEVER interpolate notification text into the PowerShell source:
    # error strings can carry quotes or page content (command
    # injection), and a lone apostrophe breaks the PS string. Pass the
    # XML-escaped <text> nodes base64-encoded; PowerShell only decodes.
    from base64 import b64encode
    from xml.sax.saxutils import escape as _xml_escape
    t_node = f"<text>{_xml_escape(str(title)[:200])}</text>"
    b_node = f"<text>{_xml_escape(str(body)[:350])}</text>"
    t64 = b64encode(t_node.encode("utf-8")).decode("ascii")
    b64 = b64encode(b_node.encode("utf-8")).decode("ascii")
    ps = (
        "$ErrorActionPreference='Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager,"
        " Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument,"
        " Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]"
        " | Out-Null;"
        f"$t=[Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{t64}'));"
        f"$b=[Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{b64}'));"
        "$x=New-Object Windows.Data.Xml.Dom.XmlDocument;"
        "$x.LoadXml('<toast><visual>"
        "<binding template=\"ToastGeneric\">'+$t+$b+"
        "'</binding></visual></toast>');"
        "$n=New-Object Windows.UI.Notifications.ToastNotification $x;"
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('JobPilot').Show($n)"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode != 0:
            err = (result.stderr or b"").decode("utf-8", "replace")[:160]
            log(f"toast failed (exit {result.returncode}): {err}")
            return False
        return True
    except Exception as e:
        log(f"toast failed: {e}")
        return False


def _send_email(title: str, body: str, mail: dict, log) -> bool:
    try:
        msg = EmailMessage()
        msg["Subject"] = f"JobPilot: {title}"
        msg["From"] = mail.get("username") or mail.get("from") or ""
        msg["To"] = mail.get("to") or msg["From"]
        msg.set_content(body)
        with smtplib.SMTP(mail["server"], int(mail.get("port", 587)),
                          timeout=20) as s:
            s.starttls()
            if mail.get("username"):
                pw = mail.get("password") or ""
                if mail.get("password_enc"):
                    pw = _decrypt_password(str(mail["password_enc"]))
                s.login(mail["username"], pw)
            s.send_message(msg)
        return True
    except Exception as e:
        log(f"email failed: {e}")
        return False


def _send_telegram(title: str, body: str, tg: dict, log) -> bool:
    try:
        text = f"*JobPilot: {title}*\n{body}"
        url = (f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage?"
               + urllib.parse.urlencode({
                   "chat_id": tg["chat_id"],
                   "text": text,
                   "parse_mode": "Markdown",
               }))
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = json.loads(r.read().decode()).get("ok")
        return bool(ok)
    except Exception as e:
        log(f"telegram failed: {e}")
        return False


# ------------------------------------------------------------- public

def send(title: str, body: str, cfg: dict = None, log=print) -> bool:
    """Fan out to every enabled channel. Never raises."""
    n = _cfg(cfg)
    sent = False
    if n.get("toast"):
        try:
            sent |= _send_toast(title, body, log)
        except Exception as e:
            log(f"toast failed: {e}")
    if n["email"].get("enabled") and n["email"].get("server"):
        try:
            sent |= _send_email(title, body, n["email"], log)
        except Exception as e:
            log(f"email failed: {e}")
    if n["telegram"].get("enabled") and n["telegram"].get("bot_token"):
        try:
            sent |= _send_telegram(title, body, n["telegram"], log)
        except Exception as e:
            log(f"telegram failed: {e}")
    return sent


def send_test(cfg: dict = None, log=print) -> bool:
    return send("Test notification",
                "If you can read this, JobPilot notifications work.",
                cfg=cfg, log=log)


def summarize_run(site_label: str, action: str, events: dict,
                  error: str = None, cfg: dict = None, log=print):
    """Compose and send the end-of-run ping. `events` maps event kind ->
    count since the run started (from the site's own events table)."""
    submitted = events.get("applied", 0)
    dry = events.get("dry_run", 0)
    parked = events.get("needs_answers", 0)
    walls = {k: v for k, v in events.items() if k in WALL_EVENTS and v}

    lines = []
    if submitted or dry:
        lines.append(f"{site_label} {action}: submitted {submitted}"
                     + (f", practice {dry}" if dry else ""))
    else:
        lines.append(f"{site_label} {action} finished (no submissions)")
    if parked:
        lines.append(f"{parked} application(s) parked -- answers needed "
                     "(answers_needed.log)")
    if walls:
        lines.append("walls: " + ", ".join(f"{k} x{v}"
                                           for k, v in walls.items()))
    if error:
        lines.append(f"ERROR: {error[:200]}")
    if len(lines) <= 1 and not submitted:
        # nothing interesting happened: stay quiet unless walls/errors
        if not walls and not error:
            return False
    return send(f"{site_label} run finished", "\n".join(lines),
                cfg=cfg, log=log)


def events_since(conn, started_epoch: float) -> dict:
    """Event kind -> count since the run started (for the run ping)."""
    from datetime import datetime, timezone
    ts = datetime.fromtimestamp(started_epoch, tz=timezone.utc).isoformat(
        timespec="seconds")
    out = {}
    for r in conn.execute(
            """SELECT kind, COUNT(*) AS c FROM events
               WHERE ts >= ? AND kind IN ('applied', 'dry_run',
               'needs_answers', 'apply_throttle', 'soft_block', 'captcha',
               'daily_limit')
               GROUP BY kind""", (ts,)):
        out[r["kind"]] = r["c"]
    return out


if __name__ == "__main__":
    # tiny helper: encrypt a mail password for notify.email.password_enc
    if len(sys.argv) > 1 and sys.argv[1] == "enc":
        pw = input("mail password: ")
        print("password_enc:", encrypt_password(pw))
    else:
        send_test()
