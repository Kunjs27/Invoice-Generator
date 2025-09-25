# app.py
from flask import (
    Flask, render_template, request,
    redirect, url_for, flash,
    make_response
)
from firebase.firebase import FirebaseApplication
from num2words import num2words
import datetime
import asyncio
from pyppeteer import launch
from werkzeug.utils import secure_filename
import base64
app = Flask(__name__)
app.secret_key = 'secretkey'
ALLOWED_EXTENSIONS = {'png','jpg','jpeg','gif'}
def allowed_file(fn):
    return '.' in fn and fn.rsplit('.',1)[1].lower() in ALLOWED_EXTENSIONS
# ——— Firebase setup —————————————————————————
fb_app = FirebaseApplication(
    "https://invoice-generator-4efa3-default-rtdb.asia-southeast1.firebasedatabase.app/",
    None
)

# ——— HTML → PDF via headless Chrome —————————————————
async def _html_to_pdf(html: str, base_url: str) -> bytes:
    browser = await launch({
        'headless': True,
        'args': ['--no-sandbox','--disable-setuid-sandbox']
    })
    page = await browser.newPage()
    await page.goto(base_url, {'waitUntil': 'networkidle0'})
    await page.setContent(html, {'waitUntil': 'networkidle0'})
    pdf = await page.pdf({
        'format': 'A4',
        'printBackground': True,
        'margin': {
            'top':    '1cm',
            'bottom': '1cm',
            'left':   '1cm',
            'right':  '1cm',
        }
    })
    await browser.close()
    return pdf


def html_to_pdf(html: str, base_url: str) -> bytes:
    """Run the coroutine in a fresh event-loop to avoid ‘closed loop’ errors."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_html_to_pdf(html, base_url))
    finally:
        loop.close()


# ——— Routes —————————————————————————————————————
@app.route('/')
def root():
    return redirect(url_for('generate_invoice'))

# New route to handle cookie consent acceptance (now also handles rejection)
@app.route("/handle_cookie_consent/<action>")
def handle_cookie_consent_route(action):
    resp = make_response(redirect(url_for("generate_invoice")))
    if action == "accept":
        resp.set_cookie("cookie_consent", "accepted", max_age=60 * 60 * 24 * 365)
    elif action == "reject":
        resp.set_cookie("cookie_consent", "rejected", max_age=60 * 60 * 24 * 365)
        resp.delete_cookie("customer") # Delete customer cookie on reject
    return resp

@app.route('/generate', methods=['GET', 'POST'])
def generate_invoice():
    # Check for cookie consent
    cookie_consent = request.cookies.get("cookie_consent")
    # Show banner if consent is neither 'accepted' nor 'rejected'
    show_cookie_banner = (cookie_consent not in ["accepted", "rejected"])

    # pull any previously-saved customer name from a cookie
    # Only retrieve if consent was accepted
    saved_customer = ""
    if cookie_consent == "accepted":
        saved_customer = request.cookies.get("customer", "")
        
        
    if request.method == 'POST':
        # 1) Collect form inputs
        customer     = request.form.get('customer','')
        phone        = request.form.get('phone','')
        date         = request.form.get('date','')
        address      = request.form.get('address','')
        pan          = request.form.get('pan','')
        email        = request.form.get('email','')
        account_name = request.form.get('account_name','')
        bank_name    = request.form.get('bank_name','')
        account_no   = request.form.get('account_no','')
        ifsc         = request.form.get('ifsc','')
        upi          = request.form.get('upi','')
        gstin        = request.form.get('gstin','').strip()
        items   = request.form.getlist('items[]')
        qtys    = request.form.getlist('quantities[]')
        prices  = request.form.getlist('prices[]')
        display_id = request.form.get('inid','')
         # 2) Compute totals safely (ignore empty rows)
        line_totals = []
        for q, p in zip(qtys, prices):
            if q.strip() and p.strip():
                try:
                    line_totals.append(int(q) * float(p))
                except ValueError:
                    flash("Invalid quantity or price entered", "error")
                    return redirect(url_for("generate_invoice"))

        subtotal = round(sum(line_totals), 2)
        
        cgst = sgst = igst = 0.0
        if request.form.get('apply_gst') == 'yes':
            if request.form.get('state')=='Maharashtra':
                cgst = sgst = round(subtotal*0.09,2)
            else:
                igst = round(subtotal*0.18,2)

        gst_amount = round(cgst+sgst+igst,2)
        grand    = round(subtotal + gst_amount,2)
        tds_value  =0.02*subtotal
        gst_amount = round(cgst+sgst+igst,2)
        grand      = round(subtotal + gst_amount-tds_value,2)
        signature_data = None
        file = request.files.get('digital_signature')
        if file and allowed_file(file.filename):
            b = file.read()
            b64 = base64.b64encode(b).decode('ascii')
            signature_data = f"data:{file.mimetype};base64,{b64}"

        # 3) Build payload
        invoice_payload = {
            "customer_name": customer,
            "phone":         phone,
            "date":          date,
            "address":       address,
            "pan":           pan,
            "email":         email,
            "account_name":  account_name,
            "bank_name":     bank_name,
            "account_no":    account_no,
            "ifsc":          ifsc,
            "upi":           upi,
            "gstin":         gstin,
            "num_of_items":  len(items),
            "subtotal":      round(subtotal,2),
            "cgst":          cgst,
            "sgst":          sgst,
            "igst":          igst,
            "gst":           gst_amount,
            "total":         grand,
            "gst_applied":   (request.form.get('apply_gst')=='yes'),
            "state":         request.form.get('state',''),
            "created_at":    datetime.datetime.utcnow().isoformat()+"Z",
            "paid": False,
            "tds":tds_value,
            'display_id':display_id,
            "signature_data": signature_data
        }

        # 4) Find next numeric ID
        raw = fb_app.get('/invoices', None) or {}
        if isinstance(raw, dict):
            existing = [int(k) for k in raw.keys() if k.isdigit()]
        elif isinstance(raw, list):
            # list entries might be None or dicts
            existing = [i for i,v in enumerate(raw) if isinstance(v, dict)]
        else:
            existing = []
        next_id = str(max(existing)+1) if existing else '1'

        # 5) Save invoice and each line‐item
        fb_app.put('/invoices', next_id, invoice_payload)
        
        for idx, (n,q,p) in enumerate(zip(items,qtys,prices), start=1):
            if not (n.strip() and q.strip() and p.strip()):
                continue  # skip blank lines
            item_payload = {
                "item_name":   n,
                "description": n,
                "quantity":    int(q),
                "unit_price":  round(float(p),2),
                "total_price": round(int(q)*float(p),2)
            }
            fb_app.put(f'/invoices/{next_id}/items', str(idx), item_payload)

        flash(f"Invoice #{next_id} created successfully!","success")
         # 6)   Save customer name in a cookie ONLY if consent was accepted
        resp = make_response(redirect(url_for("print_invoice",
                                              invoice_id=next_id)))
        if request.cookies.get("cookie_consent") == "accepted":
            resp.set_cookie("customer", customer, max_age=60 * 60 * 24 * 365)
        else:
            # If consent was rejected or not given, ensure customer cookie is not set
            resp.delete_cookie("customer")
        return resp

    # GET request → render form, injecting saved name
    return render_template(
        "generate.html",
        today=datetime.date.today().isoformat(),
        customer=saved_customer,
        show_cookie_banner=show_cookie_banner # Pass this to the template
    )



        
@app.route('/print/<invoice_id>')
def print_invoice(invoice_id):
    # Fetch invoice
    inv = fb_app.get(f'/invoices/{invoice_id}', None)
    if not inv:
        flash(f"Invoice #{invoice_id} not found", "error")
        return redirect(url_for('generate_invoice'))

    # Fetch items
    raw_items = fb_app.get(f'/invoices/{invoice_id}/items', None) or {}
    if isinstance(raw_items, dict):
        payloads = raw_items.values()
    elif isinstance(raw_items, list):
        payloads = [v for v in raw_items if isinstance(v, dict)]
    else:
        payloads = []
    items = [
    (
      it.get('item_name',''),
      it.get('quantity',0),
      it.get('unit_price',0.0),
      it.get('total_price',0.0)
    )
    for it in payloads
    ]

    # Totals & words
    subtotal   = inv.get('subtotal', sum(i[3] for i in items))
    gst_amount = inv.get('gst', round(subtotal * 0.18, 2))
    tds_value  = inv.get('tds', round(subtotal * 0.02, 2))
    total      = inv.get('total', round(subtotal + gst_amount - tds_value, 2))
    display_id = inv.get("display_id", invoice_id)
    signature_data = inv.get('signature_data')
    try:
        words = num2words(total, lang='en_IN')
    except NotImplementedError:
        words = num2words(total, lang='en')
    invoice_words = words.replace('point','and').title() + ' Only'

    invoice = (
        invoice_id,
        inv.get('customer_name',''),
        inv.get('phone',''),
        inv.get('date',''),
        round(subtotal,2),
        round(gst_amount,2),
        round(total,2),
    )

    return render_template(
        'print_invoice.html',
        invoice=invoice,
        items=items,
        invoice_words=invoice_words,
        gst_applied=inv.get('gst_applied',False),
        invoice_state=inv.get('state','').lower(),
        gst_cgst=round(inv.get('cgst',0.0),2),
        gst_sgst=round(inv.get('sgst',0.0),2),
        gst_amount=round(inv.get('gst',0.0),2),
        tds_value = tds_value,
        gstin=inv.get('gstin',''),
        address=inv.get('address',''),
        pan=inv.get('pan',''),
        email=inv.get('email',''),
        account_name=inv.get('account_name',''),
        bank_name=inv.get('bank_name',''),
        account_no=inv.get('account_no',''),
        ifsc=inv.get('ifsc',''),
        upi=inv.get('upi',''),
        display_id = display_id,
        signature_data=signature_data
    )


@app.route('/print/<invoice_id>.pdf')
def print_invoice_pdf(invoice_id):
    # gather same data as above…
    inv = fb_app.get(f'/invoices/{invoice_id}', None)
    if not inv:
        flash(f"Invoice #{invoice_id} not found", "error")
        return redirect(url_for('generate_invoice'))

    raw_items = fb_app.get(f'/invoices/{invoice_id}/items', {}) or {}
    items = [
        (
          it.get('item_name',''),
          it.get('quantity',0),
          it.get('unit_price',0.0),
          it.get('total_price',0.0)
        )
        for it in raw_items.values()
    ]

    subtotal   = inv.get('subtotal',0)
    cgst       = inv.get('cgst',0.0)
    sgst       = inv.get('sgst',0.0)
    igst       = inv.get('igst',0.0)
    gst_amount = inv.get('gst',0.0)
    total      = inv.get('total',0.0)
    try:
        words = num2words(total, lang='en_IN')
    except NotImplementedError:
        words = num2words(total, lang='en')
    invoice_words = words.replace('point','and').title() + ' Only'

    invoice = (
        invoice_id,
        inv.get('customer_name',''),
        inv.get('phone',''),
        inv.get('date',''),
        round(subtotal,2),
        round(gst_amount,2),
        round(total,2),
    )

    # render same HTML
    html = render_template(
      'print_invoice.html',
      invoice=invoice,
      items=items,
      invoice_words=invoice_words,
      gst_applied=inv.get('gst_applied',False),
      invoice_state=inv.get('state','').lower(),
      gst_cgst=cgst,
      gst_sgst=sgst,
      gst_amount=gst_amount,
      gstin=inv.get('gstin',''),
      address=inv.get('address',''),
      pan=inv.get('pan',''),
      email=inv.get('email',''),
      account_name=inv.get('account_name',''),
      bank_name=inv.get('bank_name',''),
      account_no=inv.get('account_no',''),
      ifsc=inv.get('ifsc',''),
      upi=inv.get('upi','')
    )

    # convert and stream PDF
    base_url = request.url_root
    pdf_bytes = html_to_pdf(html, base_url)
    resp = make_response(pdf_bytes)
    resp.headers['Content-Type']        = 'application/pdf'
    resp.headers['Content-Disposition'] = f'inline; filename=invoice_{invoice_id}.pdf'
    return resp


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
