"""Buyer statements: WhatsApp text and PDF."""
from __future__ import annotations

import io

from ..models import Business, Sale
from . import accounts, whatsapp
from .inbox import business_today


def statement_params(business: Business, sale: Sale) -> list:
    s = accounts.summarize(sale, business_today(business))
    nxt = (f"KES {s.next_due.outstanding:,.0f} due {s.next_due.installment.due_date:%d %b %Y}"
           if s.next_due and s.balance > 0 else "none - account cleared")
    return [sale.customer.name.split()[0], sale.plot.label, sale.account_ref, f"{s.total_due:,.0f}",
            f"{s.total_paid:,.0f}", f"{s.balance:,.0f}", nxt]


def send_whatsapp_statement(db, business: Business, sale: Sale, user=None):
    # Statements are requested by the customer/staff: sent as a template but outside the automated caps
    return whatsapp.send_template(db, business, sale.customer, "account_statement", statement_params(business, sale),
                                  user=user, enforce_policy=False) if sale.customer.can_message else None


def pdf(business: Business, sale: Sale) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    today = business_today(business)
    s = accounts.summarize(sale, today)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm,
                            bottomMargin=18 * mm, title=f"Statement {sale.account_ref}")
    st = getSampleStyleSheet()
    el = [Paragraph(business.name, st["Title"]),
          Paragraph(f"Statement of account as at {today:%d %B %Y}", st["Heading2"]),
          Paragraph(f"<b>Customer:</b> {sale.customer.name}<br/><b>Property:</b> {sale.plot.label}<br/>"
                    f"<b>Plan:</b> {sale.plan.name}<br/><b>Account number (M-Pesa Paybill {business.paybill or '-'}):</b> "
                    f"{sale.account_ref}", st["Normal"]), Spacer(1, 6 * mm)]
    summary = [["Price", f"KES {s.total_due:,.2f}"], ["Total paid", f"KES {s.total_paid:,.2f}"],
               ["Balance", f"KES {s.balance:,.2f}"], ["Arrears", f"KES {s.arrears:,.2f}"],
               ["Status", s.status_label]]
    if s.next_due and s.balance > 0:
        summary.append(["Next payment", f"KES {s.next_due.outstanding:,.2f} on {s.next_due.installment.due_date:%d %b %Y}"])
    t = Table(summary, colWidths=[50 * mm, 80 * mm])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey), ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke)]))
    el += [t, Spacer(1, 6 * mm), Paragraph("Payments received", st["Heading3"])]
    rows = [["Date", "M-Pesa / ref", "Amount (KES)"]] + [
        [f"{p.trans_time:%d %b %Y}", p.trans_id, f"{p.amount:,.2f}"] for p in sale.payments if p.status in ("matched", "allocated")]
    if len(rows) == 1:
        rows.append(["-", "No payments yet", "-"])
    t = Table(rows, colWidths=[35 * mm, 60 * mm, 40 * mm], repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey), ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                           ("ALIGN", (2, 1), (2, -1), "RIGHT")]))
    el += [t, Spacer(1, 6 * mm), Paragraph("Payment schedule", st["Heading3"])]
    rows = [["#", "Due date", "Amount", "Paid", "Outstanding"]] + [
        [("Deposit" if x.installment.seq == 0 else str(x.installment.seq)), f"{x.installment.due_date:%d %b %Y}",
         f"{x.installment.amount:,.0f}", f"{x.paid:,.0f}", f"{x.outstanding:,.0f}"] for x in s.instalments]
    t = Table(rows, colWidths=[20 * mm, 35 * mm, 35 * mm, 35 * mm, 35 * mm], repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.grey), ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                           ("FONTSIZE", (0, 0), (-1, -1), 8), ("ALIGN", (2, 1), (-1, -1), "RIGHT")]))
    el += [t, Spacer(1, 6 * mm),
           Paragraph("Always pay using the account number above so your payment is posted automatically.", st["Italic"])]
    doc.build(el)
    return buf.getvalue()
