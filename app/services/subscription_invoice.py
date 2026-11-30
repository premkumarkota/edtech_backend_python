"""
Subscription invoices: number → PDF → email (Mailgun).

Flow
  activate_subscription() succeeds (app verify-payment OR Razorpay webhook,
  whichever is first; it returns None for the second, so we send once)
    → the caller schedules send_invoice_in_background(sub.id)
    → issue_number() gives the subscription its invoice number (once, ever)
    → build_pdf() renders an A4 PDF
    → email_service.send_email() mails it to the student's email
    → result stored on the subscription (invoice_email_status / _error / _to / _at)

Admin can resend: POST /api/admin/subscriptions/{id}/resend-invoice (the
number never changes, only the email is sent again).

Email problems never break payment: every public function here catches
everything and records the outcome instead.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from html import escape
from pathlib import Path

from fpdf import FPDF
from fpdf.fonts import FontFace
from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import SessionLocal
from app.models.subscription import StudentSubscription, SubscriptionStatus
from app.services import email_service

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "mymentor_logo.png"

# Statuses stored in student_subscriptions.invoice_email_status
SENT = "sent"
FAILED = "failed"
NO_EMAIL = "no_email"
NOT_CONFIGURED = "not_configured"

# A subscription that was paid for (even if later replaced/expired) has an invoice.
_INVOICEABLE = {
    SubscriptionStatus.ACTIVE.value,
    SubscriptionStatus.SUPERSEDED.value,
    SubscriptionStatus.EXPIRED.value,
    SubscriptionStatus.CANCELLED.value,
}


def is_eligible(sub: StudentSubscription) -> bool:
    return bool(sub.invoice_number) or (
        sub.status in _INVOICEABLE and bool(sub.razorpay_payment_id)
    )


# ─── Numbering ────────────────────────────────────────────────

def _financial_year(when: datetime) -> str:
    """Indian FY: April–March. 28 Nov 2026 → "26-27"."""
    d = when.astimezone(IST)
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


def issue_number(db: Session, sub: StudentSubscription) -> str:
    """Give the subscription its invoice number (once). Caller commits."""
    if sub.invoice_number:
        return sub.invoice_number
    seq = db.execute(text("SELECT nextval('subscription_invoice_seq')")).scalar_one()
    now = datetime.now(timezone.utc)
    sub.invoice_number = f"{settings.INVOICE_PREFIX}/{_financial_year(now)}/{seq:06d}"
    sub.invoice_issued_at = now
    db.flush()
    return sub.invoice_number


def payload(sub: StudentSubscription) -> dict:
    """Invoice fields for API responses (admin)."""
    return {
        "invoice_number": sub.invoice_number,
        "invoice_issued_at": sub.invoice_issued_at.isoformat() if sub.invoice_issued_at else None,
        "invoice_available": is_eligible(sub),
        "invoice_email_status": sub.invoice_email_status,
        "invoice_emailed_to": sub.invoice_emailed_to,
        "invoice_emailed_at": sub.invoice_emailed_at.isoformat() if sub.invoice_emailed_at else None,
        "invoice_email_error": sub.invoice_email_error,
    }


# ─── Money helpers ────────────────────────────────────────────

def _money(value) -> str:
    """Indian grouping: 1234567.5 → "Rs. 12,34,567.50"."""
    amount = round(float(value or 0), 2)
    sign = "-" if amount < 0 else ""
    rupees, paise = f"{abs(amount):.2f}".split(".")
    if len(rupees) > 3:
        head, tail = rupees[:-3], rupees[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        rupees = ",".join(groups + [tail])
    return f"{sign}Rs. {rupees}.{paise}"


_ONES = (
    "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen",
)
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _two(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return (_TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else "")).strip()


def _three(n: int) -> str:
    hundred, rest = divmod(n, 100)
    parts = []
    if hundred:
        parts.append(f"{_ONES[hundred]} Hundred")
    if rest:
        parts.append(_two(rest))
    return " ".join(parts)


def amount_in_words(value) -> str:
    """Indian system (lakh / crore): 1499 → "Rupees One Thousand Four Hundred Ninety Nine Only"."""
    amount = round(float(value or 0), 2)
    rupees = int(amount)
    paise = int(round((amount - rupees) * 100))
    if rupees == 0:
        words = "Zero"
    else:
        parts = []
        crore, rupees = divmod(rupees, 10_000_000)
        lakh, rupees = divmod(rupees, 100_000)
        thousand, rupees = divmod(rupees, 1000)
        if crore:
            parts.append(f"{_three(crore % 1000)} Crore")
        if lakh:
            parts.append(f"{_two(lakh)} Lakh")
        if thousand:
            parts.append(f"{_two(thousand)} Thousand")
        if rupees:
            parts.append(_three(rupees))
        words = " ".join(parts)
    out = f"Rupees {words}"
    if paise:
        out += f" and {_two(paise)} Paise"
    return out + " Only"


# ─── PDF ──────────────────────────────────────────────────────

_SAFE = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "•": "-", "₹": "Rs.", " ": " ",
})


def _t(value) -> str:
    """The built-in PDF font is Latin-1 only; never crash on other scripts."""
    return str(value or "").translate(_SAFE).encode("latin-1", "replace").decode("latin-1")


def _date(when: datetime | None) -> str:
    return when.astimezone(IST).strftime("%d %b %Y") if when else "-"


INDIGO = (80, 72, 229)       # #5048E5 — MyMentor brand (Razorpay checkout theme)
SLATE_900 = (15, 23, 42)
SLATE_500 = (100, 116, 139)
SLATE_200 = (226, 232, 240)


def _amount(sub: StudentSubscription) -> float:
    if sub.amount_paid is not None:
        return float(sub.amount_paid)
    return float(sub.plan.price) if sub.plan else 0.0


def _plan_lines(sub: StudentSubscription) -> list[str]:
    """What the student bought, from the purchase-time snapshot."""
    plan = sub.plan
    lines = []
    if plan and plan.validity_days:
        lines.append(f"Validity: {plan.validity_days} days ({_date(sub.started_at)} to {_date(sub.expires_at)})")
    if sub.video_call_minutes_total:
        minutes = f"Live tutor video calls: {sub.video_call_minutes_total} minutes"
        if sub.carried_over_minutes:
            minutes += f" (includes {sub.carried_over_minutes} carried over)"
        lines.append(minutes)
    if plan is not None:
        lines.append(
            "Mock tests: unlimited" if sub.mock_tests_allowed == 0
            else f"Mock tests: {sub.mock_tests_allowed}"
        )
    return lines


def render_invoice_pdf(
    *,
    invoice_number: str | None,
    issued_at: datetime | None,
    order_id: str | None,
    payment_id: str | None,
    bill_name: str,
    bill_lines: list[str | None],
    description: str,
    total: float,
    gst: bool = True,
) -> bytes:
    """Shared A4 invoice layout (subscriptions + home-tuition lead plans).
    gst=False → title "INVOICE", no GSTIN line, no "inclusive of taxes" note."""
    show_gstin = gst and bool(settings.INVOICE_SELLER_GSTIN)
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(15, 15, 15)
    pdf.add_page()
    pdf.set_title(f"Invoice {invoice_number}")
    pdf.set_author(settings.INVOICE_SELLER_NAME)
    width = pdf.w - pdf.l_margin - pdf.r_margin

    # Header: logo + brand left, title right.
    top = pdf.get_y()
    logo_size = 16
    text_x = pdf.l_margin
    if LOGO_PATH.exists():
        try:
            pdf.image(str(LOGO_PATH), x=pdf.l_margin, y=top - 2, w=logo_size, h=logo_size)
            text_x = pdf.l_margin + logo_size + 3
        except Exception:  # a bad logo file must never block the invoice
            text_x = pdf.l_margin
    pdf.set_xy(text_x, top + 1)
    pdf.set_text_color(*INDIGO)
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(width / 2 - (text_x - pdf.l_margin), 10, "MyMentor")
    pdf.set_text_color(*SLATE_900)
    pdf.set_font("Helvetica", "B", 16)
    title = "TAX INVOICE" if show_gstin else "INVOICE"
    pdf.cell(width / 2, 10, title, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(max(pdf.get_y(), top + logo_size) + 1)

    # Seller.
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, _t(settings.INVOICE_SELLER_NAME), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*SLATE_500)
    pdf.multi_cell(width * 0.6, 4.5, _t(settings.INVOICE_SELLER_ADDRESS), new_x="LMARGIN", new_y="NEXT")
    if show_gstin:
        pdf.cell(0, 5, _t(f"GSTIN: {settings.INVOICE_SELLER_GSTIN}"), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_draw_color(*SLATE_200)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + width, pdf.get_y())
    pdf.ln(4)

    # Invoice facts (left) + bill to (right).
    facts = [
        ("Invoice No.", invoice_number or "-"),
        ("Invoice date", _date(issued_at)),
        ("Order ID", order_id or "-"),
        ("Payment ID", payment_id or "-"),
        ("Payment", "Paid online (Razorpay)"),
    ]
    top = pdf.get_y()
    for label, value in facts:
        pdf.set_text_color(*SLATE_500)
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(26, 5.5, label)
        pdf.set_text_color(*SLATE_900)
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(width / 2 - 26, 5.5, _t(value), new_x="LMARGIN", new_y="NEXT")
    left_bottom = pdf.get_y()

    right_x = pdf.l_margin + width / 2 + 4
    pdf.set_xy(right_x, top)
    pdf.set_text_color(*SLATE_500)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(0, 5, "BILL TO", new_x="LEFT", new_y="NEXT")
    pdf.set_text_color(*SLATE_900)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5.5, _t(bill_name), new_x="LEFT", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    for line in bill_lines:
        if line:
            pdf.cell(0, 5, _t(line), new_x="LEFT", new_y="NEXT")
    pdf.set_xy(pdf.l_margin, max(left_bottom, pdf.get_y()) + 5)

    # Item table.
    pdf.set_font("Helvetica", "", 9)
    pdf.set_draw_color(*SLATE_200)
    head = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=INDIGO)
    with pdf.table(
        col_widths=(8, 112, 12, 30),
        text_align=("CENTER", "LEFT", "CENTER", "RIGHT"),
        headings_style=head,
        line_height=5.5,
        borders_layout="HORIZONTAL_LINES",
        padding=1.5,
    ) as table:
        table.row(["#", "Description", "Qty", "Amount"])
        table.row(["1", _t(description), "1", _money(total)])

    # Totals.
    pdf.ln(3)
    label_w, value_w = 50, 35
    x = pdf.l_margin + width - label_w - value_w
    pdf.set_x(x)
    pdf.set_text_color(*SLATE_500)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(label_w, 6, "Subtotal")
    pdf.set_text_color(*SLATE_900)
    pdf.cell(value_w, 6, _money(total), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(x)
    pdf.line(x, pdf.get_y(), x + label_w + value_w, pdf.get_y())
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(label_w, 8, "Total paid")
    pdf.cell(value_w, 8, _money(total), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_text_color(*SLATE_500)
    pdf.multi_cell(0, 5, _t(f"Amount in words: {amount_in_words(total)}"), new_x="LMARGIN", new_y="NEXT")

    # Footer.
    pdf.ln(8)
    pdf.set_font("Helvetica", "", 8)
    notes = [
        f"Questions about this invoice? Write to {settings.INVOICE_SUPPORT_EMAIL} quoting {invoice_number}.",
        "This is a computer-generated invoice and does not need a signature.",
    ]
    if gst:
        notes.insert(0, "Prices are inclusive of all applicable taxes.")
    for note in notes:
        pdf.multi_cell(0, 4.5, _t(note), new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def build_pdf(sub: StudentSubscription) -> bytes:
    """A4 invoice for one subscription (loaded with plan + student)."""
    plan_name = sub.plan.name if sub.plan else f"Plan #{sub.plan_id}"
    description = f"MyMentor subscription - {plan_name}"
    details = _plan_lines(sub)
    if details:
        description += "\n" + "\n".join(details)
    student = sub.student
    return render_invoice_pdf(
        invoice_number=sub.invoice_number,
        issued_at=sub.invoice_issued_at,
        order_id=sub.razorpay_order_id,
        payment_id=sub.razorpay_payment_id,
        bill_name=(student.name if student else None) or "Student",
        bill_lines=[student.phone_number if student else None, student.email if student else None],
        description=description,
        total=_amount(sub),
        gst=True,
    )


def pdf_filename(sub: StudentSubscription) -> str:
    safe = (sub.invoice_number or str(sub.id)).replace("/", "-")
    return f"MyMentor-Invoice-{safe}.pdf"


# ─── Email ────────────────────────────────────────────────────

def _email_bodies(sub: StudentSubscription) -> tuple[str, str, str]:
    name = ((sub.student.name if sub.student else None) or "there").strip()
    first = name.split()[0] if name else "there"
    plan_name = sub.plan.name if sub.plan else "MyMentor"
    total = _money(_amount(sub))
    subject = f"Your MyMentor invoice {sub.invoice_number} ({plan_name})"
    details = _plan_lines(sub)
    text_body = (
        f"Hi {first},\n\n"
        f"Thank you for subscribing to MyMentor. Your {plan_name} plan is now active.\n"
        + "".join(f"- {d}\n" for d in details)
        + f"\nAmount paid: {total}\nInvoice No.: {sub.invoice_number}\n\n"
        "Your invoice is attached as a PDF.\n\n"
        f"Questions? Reply to this email or write to {settings.INVOICE_SUPPORT_EMAIL}.\n\n"
        "Team MyMentor"
    )
    rows = "".join(
        f"<tr><td style='padding:4px 0;color:#334155;font-size:13px'>{escape(d)}</td></tr>"
        for d in details
    )
    html_body = f"""\
<div style="font-family:Arial,Helvetica,sans-serif;background:#f8fafc;padding:24px">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;padding:28px">
    <div style="font-size:22px;font-weight:bold;color:#5048E5">MyMentor</div>
    <p style="color:#0f172a;font-size:15px">Hi {escape(first)},</p>
    <p style="color:#334155;font-size:14px;line-height:1.5">
      Thank you for subscribing to MyMentor. Your <b>{escape(plan_name)}</b> plan is now active.
      Your invoice is attached as a PDF.
    </p>
    <table style="width:100%;border-collapse:collapse;border-top:1px solid #e2e8f0;margin-top:12px">
      {rows}
      <tr><td style="padding:10px 0;border-top:1px solid #e2e8f0;font-weight:bold;font-size:14px">
        Amount paid: {escape(total)}</td></tr>
    </table>
    <p style="color:#64748b;font-size:12px">Invoice No. {escape(sub.invoice_number or '')}</p>
    <p style="color:#64748b;font-size:12px;line-height:1.5">
      Questions? Just reply to this email or write to {escape(settings.INVOICE_SUPPORT_EMAIL)}.<br>
      {escape(settings.INVOICE_SELLER_NAME)}
    </p>
  </div>
</div>"""
    return subject, html_body, text_body


def send_invoice(db: Session, subscription_id: int, *, to: str | None = None) -> dict:
    """
    Issue (if needed) and email the invoice for one subscription. Commits.
    Never raises for email problems — the result is saved on the subscription
    and returned: {"status": sent|failed|no_email|not_configured|not_ready, ...}.
    """
    sub = (
        db.query(StudentSubscription)
        .options(joinedload(StudentSubscription.plan), joinedload(StudentSubscription.student))
        .filter(StudentSubscription.id == subscription_id)
        .with_for_update(of=StudentSubscription)
        .first()
    )
    if sub is None:
        return {"status": FAILED, "error": "Subscription not found"}
    if not is_eligible(sub):
        db.rollback()
        return {"status": "not_ready", "error": "This subscription has not been paid"}

    issue_number(db, sub)
    recipient = (to or (sub.student.email if sub.student else None) or "").strip()

    error = None
    if not recipient:
        status, error = NO_EMAIL, "The student has no email address"
    elif not email_service.is_configured():
        status, error = NOT_CONFIGURED, "Email is not set up on the server"
    else:
        try:
            subject, html_body, text_body = _email_bodies(sub)
            email_service.send_email(
                to=recipient,
                subject=subject,
                html=html_body,
                text=text_body,
                attachments=[(pdf_filename(sub), build_pdf(sub), "application/pdf")],
            )
            status = SENT
        except email_service.EmailError as exc:
            status, error = FAILED, str(exc)
        except Exception as exc:  # PDF bug etc. — never fail the caller
            log.exception("Invoice for subscription %s could not be sent", sub.id)
            status, error = FAILED, f"{type(exc).__name__}: {exc}"[:300]

    sub.invoice_email_status = status
    sub.invoice_email_error = error
    if status == SENT:
        sub.invoice_emailed_to = recipient
        sub.invoice_emailed_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "status": status,
        "error": error,
        "invoice_number": sub.invoice_number,
        "to": recipient or None,
    }


def send_invoice_in_background(subscription_id: int) -> None:
    """FastAPI BackgroundTasks entry point: own DB session, never raises."""
    db = SessionLocal()
    try:
        result = send_invoice(db, subscription_id)
        log.info("Invoice for subscription %s: %s", subscription_id, result.get("status"))
        if result.get("status") != SENT:
            print(f"INFO: invoice for subscription {subscription_id}: "
                  f"{result.get('status')} {result.get('error') or ''}")
    except Exception as exc:
        db.rollback()
        print(f"ERROR: invoice for subscription {subscription_id} failed: {exc}")
    finally:
        db.close()
