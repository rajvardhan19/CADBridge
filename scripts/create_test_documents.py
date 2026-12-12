"""Generate fictional PDF fixtures for the mixed cloud test folder."""
from pathlib import Path
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

ROOT = Path(__file__).resolve().parents[1] / 'drawings/CADBridge-Test-Data'
styles = getSampleStyleSheet()

def document(relative, title, lines, rows=None):
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    story = [Paragraph('FICTIONAL SAMPLE - FOR CONNECTOR TESTING ONLY', styles['Heading3']),
             Spacer(1, 16), Paragraph(title, styles['Title']), Spacer(1, 16)]
    for line in lines:
        story.extend([Paragraph(line, styles['BodyText']), Spacer(1, 12)])
    if rows:
        table = Table(rows, colWidths=[280, 65, 110])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#16324f')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
            ('TOPPADDING', (0, 0), (-1, -1), 12),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.lightgrey),
        ]))
        story.append(table)
    SimpleDocTemplate(str(path), rightMargin=54, leftMargin=54).build(story)

document('Business/Project-Brief.pdf', 'Cedar Court - Project Brief', [
    'Project ID: DEMO-2026-001 | Date: November 27, 2026',
    'Client: Example Property Group (fictional). Designer: Example Studio (fictional).',
    'Scope: demonstrate a 20 m by 10 m conceptual building outline, room labels, door blocks, dimensions, and a sheet title block.',
    'Deliverables: concept floor plan, archived revision, and a grid drawing for pagination testing.',
    'Acceptance: CADBridge discovers three DXF drawings recursively and excludes all business documents and bills from its drawing list.',
    'These documents and drawings are synthetic test fixtures, not construction documents.'
])
document('Bills/INV-DEMO-001.pdf', 'Sample Design Services Invoice', [
    'Invoice: INV-DEMO-001 | Project: DEMO-2026-001 | Currency: USD',
    'Supplier: Example Studio | Customer: Example Property Group',
    'Issued: November 27, 2026 | Due: December 27, 2026',
    'No payment is due. No bank details or real parties are represented.'
], [['Description', 'Hours', 'Amount (USD)'], ['Concept design at $100/hour', '12', '1,200.00'],
    ['Drawing review at $100/hour', '3', '300.00'], ['Tax (test fixture: 0%)', '-', '0.00'], ['Total', '15', '1,500.00']])
document('Bills/UTILITY-DEMO-002.pdf', 'Sample Electricity Bill', [
    'Bill: UTILITY-DEMO-002 | Account: TEST-0002 | Currency: USD',
    'Provider: Example Energy (fictional) | Billing period: November 1-30, 2026',
    'This is a test bill. Do not pay.'
], [['Description', 'Quantity', 'Amount (USD)'], ['Energy at $0.20/kWh', '500 kWh', '100.00'],
    ['Fixed service fee', '1', '25.00'], ['Total', '-', '125.00']])
print('Created 3 fictional PDFs')
