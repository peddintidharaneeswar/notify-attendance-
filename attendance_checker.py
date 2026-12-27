"""Daily attendance checker for RMJIT Digital Campus (digitalcampus.rmjit.com).

Logs in using Playwright with environment-variable credentials, navigates to the
attendance page, extracts subject-wise attendance, computes target-percentage
math (classes you can miss or must attend), and sends a daily summary via
Email (SMTP), Telegram, and/or Discord.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import smtplib
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

IST = timezone(timedelta(hours=5, minutes=30))

PORTAL_URL = os.environ.get("PORTAL_URL", "https://digitalcampus.rmjit.com/").strip()
USERNAME = os.environ.get("PORTAL_USER", "").strip()
PASSWORD = os.environ.get("PORTAL_PASS", "").strip()
TARGET_PERCENT = float(os.environ.get("TARGET_PERCENT", "75"))

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
NOTIFY_TO = os.environ.get("NOTIFY_TO", "").strip()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

DEBUG_SCREENSHOT = Path("attendance_debug.png")
DEBUG_TEXT = Path("attendance_debug.txt")


@dataclass
class SubjectAttendance:
    subject: str
    attended: int
    total: int

    @property
    def percent(self) -> float:
        return (self.attended / self.total * 100.0) if self.total > 0 else 0.0

    def status_note(self, target: float) -> str:
        if self.total == 0:
            return "No classes yet"
        if target >= 100.0:
            return "On track" if self.attended == self.total else "Need 100%"
        ratio = target / 100.0
        if self.percent >= target:
            can_miss = math.floor((self.attended / ratio) - self.total)
            if can_miss <= 0:
                return "At limit (miss 0)"
            return f"Safe (can miss {can_miss})"
        must_attend = math.ceil((ratio * self.total - self.attended) / (1.0 - ratio))
        return f"Short (attend next {must_attend})"


def compute_margin(attended: int, total: int, target: float) -> str:
    return SubjectAttendance("Overall", attended, total).status_note(target)


def _extract_from_tables(page: Page) -> list[list[str]]:
    """Return non-empty rows from all visible tables."""
    all_rows: list[list[str]] = []
    tables = page.locator("table")
    count = tables.count()
    for i in range(count):
        table = tables.nth(i)
        if not table.is_visible():
            continue
        rows = table.locator("tr")
        for r in range(rows.count()):
            cells = [
                re.sub(r"\s+", " ", c.inner_text()).strip()
                for c in rows.nth(r).locator("th, td").all()
            ]
            if any(cells):
                all_rows.append(cells)
    return all_rows


def _parse_subjects_from_rows(rows: list[list[str]]) -> list[SubjectAttendance]:
    """Heuristically extract (subject, attended, total) from table rows."""
    if not rows:
        return []

    header_idx: Optional[int] = None
    col_map: dict[str, int] = {}

    for idx, row in enumerate(rows[:5]):
        lowered = [c.lower() for c in row]
        if any("subject" in c or "course" in c for c in lowered) and any(
            k in c
            for c in lowered
            for k in ("present", "attended", "held", "total", "conducted", "classes")
        ):
            header_idx = idx
            for c_idx, cell in enumerate(lowered):
                if "subject" in cell or "course name" in cell or cell == "course":
                    col_map.setdefault("subject", c_idx)
                elif "present" in cell or "attended" in cell:
                    col_map.setdefault("attended", c_idx)
                elif "held" in cell or "conducted" in cell or "total" in cell:
                    col_map.setdefault("total", c_idx)
            break

    subjects: list[SubjectAttendance] = []
    data_rows = rows[header_idx + 1 :] if header_idx is not None else rows

    if {"subject", "attended", "total"}.issubset(col_map):
        s_i, a_i, t_i = col_map["subject"], col_map["attended"], col_map["total"]
        for row in data_rows:
            if max(s_i, a_i, t_i) >= len(row):
                continue
            name = row[s_i].strip()
            if not name or name.lower() in {"total", "overall", "grand total"}:
                continue
            a_match = re.search(r"\d+", row[a_i])
            t_match = re.search(r"\d+", row[t_i])
            if a_match and t_match:
                attended = int(a_match.group(0))
                total = int(t_match.group(0))
                if total >= attended and total > 0:
                    subjects.append(SubjectAttendance(name, attended, total))
        return subjects

    # Fallback: look for "X / Y" or "X/Y" patterns inside rows
    for row in data_rows:
        joined = " | ".join(row)
        frac = re.search(r"(\d+)\s*/\s*(\d+)", joined)
        if not frac:
            continue
        attended, total = int(frac.group(1)), int(frac.group(2))
        if total == 0 or attended > total:
            continue
        name = next(
            (c for c in row if re.search(r"[A-Za-z]{3,}", c) and "/" not in c),
            row[0],
        ).strip()
        if name and name.lower() not in {"total", "overall", "grand total"}:
            subjects.append(SubjectAttendance(name, attended, total))

    return subjects


def _navigate_to_attendance(page: Page) -> None:
    """Close any Notice Board overlay and click the exact 'Attendance' tab."""
    for close_sel in (
        'button:has-text("Close notice board")',
        'button[aria-label*="Close notice board" i]',
        'button[aria-label="Close" i]',
    ):
        try:
            btn = page.locator(close_sel)
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click(timeout=3000)
                page.wait_for_timeout(500)
                break
        except Exception:
            continue

    # On RMJIT StudentDashboardV1, there is both an "Attendance Bronze" badge
    # and the real tab button whose exact accessible name is "Attendance".
    try:
        exact_tab = page.get_by_role("button", name="Attendance", exact=True)
        if exact_tab.count() > 0:
            exact_tab.first.scroll_into_view_if_needed(timeout=5000)
            exact_tab.first.click(timeout=5000)
            page.wait_for_load_state("networkidle", timeout=15000)
            page.wait_for_timeout(2000)
            return
    except Exception:
        pass

    selectors = [
        'a:has-text("Attendance")',
        '[role="tab"]:has-text("Attendance")',
        '[role="menuitem"]:has-text("Attendance")',
        'nav >> text=/^attendance$/i',
    ]
    for sel in selectors:
        loc = page.locator(sel)
        try:
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.scroll_into_view_if_needed(timeout=5000)
                loc.first.click(timeout=5000)
                page.wait_for_load_state("networkidle", timeout=15000)
                page.wait_for_timeout(2000)
                return
        except PlaywrightTimeoutError:
            continue
        except Exception:
            continue


def fetch_attendance() -> tuple[str, str]:
    """Return (plain_text_summary, html_summary)."""
    if not USERNAME or not PASSWORD:
        raise RuntimeError(
            "Missing PORTAL_USER or PORTAL_PASS environment variables."
        )

    now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        try:
            page.goto(PORTAL_URL, wait_until="networkidle", timeout=30000)

            # Exact selectors verified on https://digitalcampus.rmjit.com/
            page.fill('input[name="username"]', USERNAME)
            page.fill('input[name="password"]', PASSWORD)
            page.click('button[type="submit"]')

            # Wait for Next.js SPA login redirect / dashboard render
            try:
                page.wait_for_url(lambda url: url.rstrip("/") != PORTAL_URL.rstrip("/"), timeout=15000)
            except PlaywrightTimeoutError:
                pass
            page.wait_for_load_state("networkidle", timeout=20000)
            page.wait_for_timeout(2000)

            # If still showing the login form, capture debug info and abort clearly
            if page.locator('input[name="password"]').is_visible():
                page.screenshot(path=str(DEBUG_SCREENSHOT), full_page=True)
                DEBUG_TEXT.write_text(page.inner_text("body"), encoding="utf-8")
                raise RuntimeError(
                    "Login did not proceed past the sign-in form. "
                    "Check PORTAL_USER / PORTAL_PASS or inspect attendance_debug.png."
                )

            # Wait for the student profile/dashboard loader to disappear
            for loader_text in ("Loading your dashboard", "FETCHING YOUR STUDENT PROFILE"):
                try:
                    loader = page.locator(f"text={loader_text}")
                    if loader.count() > 0:
                        loader.first.wait_for(state="hidden", timeout=30000)
                except PlaywrightTimeoutError:
                    pass
                except Exception:
                    pass

            page.wait_for_load_state("networkidle", timeout=20000)
            page.wait_for_timeout(2000)

            _navigate_to_attendance(page)
            page.wait_for_load_state("networkidle", timeout=20000)
            page.wait_for_timeout(1500)

            rows = _extract_from_tables(page)
            subjects = _parse_subjects_from_rows(rows)
            body_text = re.sub(r"\n{3,}", "\n\n", page.inner_text("body").strip())

            # Save debug artifacts if we couldn't parse structured attendance subjects
            if not subjects:
                page.screenshot(path=str(DEBUG_SCREENSHOT), full_page=True)
                nav_items = page.eval_on_selector_all(
                    "a, button",
                    "els => els.map(e => (e.innerText || e.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim() + (e.href ? ' -> ' + e.href : '')).filter(Boolean).slice(0, 80)",
                )
                debug_dump = (
                    f"URL: {page.url}\n\n"
                    f"--- LINKS/BUTTONS ---\n" + "\n".join(nav_items) + "\n\n"
                    f"--- BODY ---\n{body_text[:4000]}"
                )
                DEBUG_TEXT.write_text(debug_dump, encoding="utf-8")

            final_url = page.url
        finally:
            browser.close()

    header = f"RMJIT Digital Campus Attendance — {now_ist}"

    if subjects:
        tot_attended = sum(s.attended for s in subjects)
        tot_classes = sum(s.total for s in subjects)
        overall_pct = (tot_attended / tot_classes * 100.0) if tot_classes else 0.0
        overall_note = compute_margin(tot_attended, tot_classes, TARGET_PERCENT)

        lines = [
            header,
            f"Target: {TARGET_PERCENT:.0f}% | Overall: {tot_attended}/{tot_classes} ({overall_pct:.1f}%) — {overall_note}",
            "",
        ]
        html_rows = []
        for s in subjects:
            note = s.status_note(TARGET_PERCENT)
            flag = "OK" if s.percent >= TARGET_PERCENT else "LOW"
            lines.append(
                f"[{flag}] {s.subject}: {s.attended}/{s.total} ({s.percent:.1f}%) — {note}"
            )
            color = "#15803d" if s.percent >= TARGET_PERCENT else "#b91c1c"
            html_rows.append(
                "<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb'>{html.escape(s.subject)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:center'>{s.attended}/{s.total}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:center;color:{color};font-weight:600'>{s.percent:.1f}%</td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb'>{html.escape(note)}</td>"
                "</tr>"
            )

        html_body = (
            f"<h2>{html.escape(header)}</h2>"
            f"<p><strong>Target:</strong> {TARGET_PERCENT:.0f}% &nbsp;|&nbsp; "
            f"<strong>Overall:</strong> {tot_attended}/{tot_classes} ({overall_pct:.1f}%) — {html.escape(overall_note)}</p>"
            "<table style='border-collapse:collapse;width:100%;font-family:sans-serif;font-size:14px'>"
            "<thead><tr style='background:#f3f4f6'>"
            "<th style='padding:8px;text-align:left'>Subject</th>"
            "<th style='padding:8px'>Attended</th>"
            "<th style='padding:8px'>%</th>"
            "<th style='padding:8px;text-align:left'>Status</th>"
            "</tr></thead><tbody>"
            + "".join(html_rows)
            + "</tbody></table>"
        )
        return "\n".join(lines), html_body

    if rows:
        lines = [header, f"Page: {final_url}", "", "Raw Attendance Table:"]
        for r in rows:
            lines.append(" | ".join(r))
        plain = "\n".join(lines)
        return plain, f"<pre>{html.escape(plain)}</pre>"

    # Cleanly extract RMJIT Attendance tab status when no table/subjects are present yet
    marker_idx = body_text.find("Overall Attendance")
    if marker_idx != -1:
        section_text = body_text[marker_idx:].strip()
        # Trim trailing "Notice Board" badge if present
        section_text = re.sub(r"\n\d+\nNotice Board\s*$", "", section_text).strip()
        plain = f"{header}\nPage: {final_url}\n\n{section_text}"
        return plain, f"<h2>{html.escape(header)}</h2><pre>{html.escape(section_text)}</pre>"

    snippet = body_text[:2500] if body_text else "(empty page)"
    plain = (
        f"{header}\n"
        f"Page: {final_url}\n\n"
        "Could not locate an attendance table automatically.\n"
        "Check the uploaded attendance_debug.png artifact to tune the selector.\n\n"
        "Page text preview:\n"
        f"{snippet}"
    )
    return plain, f"<pre>{html.escape(plain)}</pre>"


def send_email(plain: str, html_body: str) -> None:
    if not (SMTP_USER and SMTP_PASS and NOTIFY_TO):
        return
    msg = EmailMessage()
    msg["Subject"] = "Daily RMJIT Attendance Summary"
    msg["From"] = SMTP_USER
    msg["To"] = NOTIFY_TO
    msg.set_content(plain)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.send_message(msg)
    print("Sent email notification.")


def send_telegram(text: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps(
        {"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Telegram API returned HTTP {resp.status}")
    print("Sent Telegram notification.")


def send_discord(text: str) -> None:
    if not DISCORD_WEBHOOK_URL:
        return
    payload = json.dumps({"content": f"```\n{text[:1900]}\n```"}).encode("utf-8")
    req = urllib.request.Request(
        DISCORD_WEBHOOK_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "RMJITAttendanceBot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Discord webhook returned HTTP {resp.status}")
    print("Sent Discord notification.")


def main() -> int:
    plain, html_body = fetch_attendance()
    print(plain)

    notified = False
    if SMTP_USER and SMTP_PASS and NOTIFY_TO:
        send_email(plain, html_body)
        notified = True
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        send_telegram(plain)
        notified = True
    if DISCORD_WEBHOOK_URL:
        send_discord(plain)
        notified = True

    if not notified:
        print(
            "\nNote: No notification secrets configured yet "
            "(Email / Telegram / Discord). Summary printed above only."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
