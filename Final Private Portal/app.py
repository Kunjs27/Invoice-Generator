import csv
import io
import datetime
import requests
import asyncio
from num2words import num2words
from collections import defaultdict
from functools import wraps
import os, base64
from werkzeug.utils import secure_filename

from flask import (
    Flask, render_template, request, redirect,
    url_for, flash, session, make_response, send_file, jsonify
)
from pyppeteer import launch

MONTHLY_TARGET = 50000
app = Flask(__name__)
app.secret_key = 'secretkey'
ALLOWED_EXTENSIONS = {'png','jpg','jpeg','gif'}
def allowed_file(fn):
    return '.' in fn and fn.rsplit('.',1)[1].lower() in ALLOWED_EXTENSIONS

# ——— Firebase setup —————————————————————————
FIREBASE_BASE = "https://invoice-generator-4efa3-default-rtdb.asia-southeast1.firebasedatabase.app/"
ACCOUNTS_URL  = f"{FIREBASE_BASE.rstrip('/')}/accounts"
INVOICES_URL  = f"{FIREBASE_BASE.rstrip('/')}/invoices"

def get_data(url):
    resp = requests.get(url + ".json")
    if not resp.ok:
        return {}
    data = resp.json() or {}
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        out = {}
        for idx, elem in enumerate(data):
            if elem is not None:
                out[str(idx)] = elem
        return out
    return {}

def put_data(url, data):
    return requests.put(url + ".json", json=data).ok

def post_data(url, data):
    resp = requests.post(url + ".json", json=data)
    return resp.ok, resp.json()

# ——— Auth decorator ——————————————————————
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'username' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

# ——— Helper: full‐page PDF via headless Chrome —————————————————————
async def _html_to_pdf(html: str) -> bytes:
    browser = await launch({
      'executablePath': r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
      'headless': True,
      'args': ['--no-sandbox','--disable-setuid-sandbox'],
        'handleSIGINT': False,
       'handleSIGTERM': False,
       'handleSIGHUP': False
    })
    page = await browser.newPage()

    # 1) load the HTML you already rendered
    await page.setContent(html)

    # 2) apply your @media print rules
    await page.emulateMedia('print')
    pdf = await page.pdf({
       'format':"A4",
      'printBackground': True,
      'margin': {
        'top':    '1cm',
        'bottom': '1cm',
        'left':   '1cm',
        'right':  '1cm'
      }
    })
    await browser.close()
    return pdf

def html_to_pdf(html: str) -> bytes:
    # NOTE: _html_to_pdf only needs `html`
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    result = loop.run_until_complete(_html_to_pdf(html))
    loop.close()
    return result

# ——— Routes —————————————————————————————————

@app.route('/')
def root():
    return redirect(url_for('dashboard') if 'username' in session else url_for('login'))

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        user, pwd = request.form['username'], request.form['password']
        for acct in get_data(ACCOUNTS_URL).values():
            if acct.get('username') == user and acct.get('password') == pwd:
                session['username'] = user
                return redirect(url_for('dashboard'))
        flash("Invalid username or password", "error")
    return render_template('login.html')

@app.route('/signup', methods=['GET','POST'])
def signup():
    if request.method == 'POST':
        user, pwd = request.form['username'], request.form['password']
        if any(a.get('username')==user for a in get_data(ACCOUNTS_URL).values()):
            flash("Username already exists", "error")
        else:
            ok, _ = post_data(ACCOUNTS_URL, {"username":user,"password":pwd})
            if ok:
                flash("Signup successful! Log in.", "success")
                return redirect(url_for('login'))
            flash("Error creating account","error")
    return render_template('signup.html')

@app.route('/logout')
@login_required
def logout():
    session.pop('username', None)
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    data = get_data(INVOICES_URL)
    summary = {}
    for inv in data.values():
        d = inv.get('date','')
        if not d: continue
        m = d[:7]
        grp = summary.setdefault(m, {"customers": set(), "sales":0.0, "count":0})
        grp["customers"].add(inv.get('customer_name',''))
        grp["sales"]   += float(inv.get('total',0.0))
        grp["count"]   += 1

    monthly = [(m, len(v["customers"]), round(v["sales"],2), v["count"])
               for m,v in sorted(summary.items())]
    this_m = datetime.date.today().strftime("%Y-%m")
    curr  = next((r for r in monthly if r[0]==this_m), None)
    sales = curr[2] if curr else 0.0
    count = curr[3] if curr else 0
    aov   = round(sales/count,2) if count else 0.0

    totals = {}
    for inv in data.values():
        if inv.get("date","")[:7] == this_m:
            n = inv.get('customer_name','')
            totals[n] = totals.get(n,0.0)+float(inv.get("total",0.0))
    top = sorted(totals.items(), key=lambda x:x[1], reverse=True)[:5]

    return render_template('dashboard.html',
        monthly=monthly, current=curr,
        monthly_target=MONTHLY_TARGET,
        aov=aov, top_customers=top
    )

@app.route('/generate', methods=['GET','POST'])
@login_required
def generate_invoice():
    if request.method == 'POST':
        f = request.form
        customer, phone, date = f.get('customer',''), f.get('phone',''), f.get('date','')
        address, pan, email    = f.get('address',''), f.get('pan',''), f.get('email','')
        acct, bank, acc_no      = f.get('account_name',''), f.get('bank_name',''), f.get('account_no','')
        ifsc, upi, gstin        = f.get('ifsc',''), f.get('upi',''), f.get('gstin','').strip()
        items  = f.getlist('items[]'); qtys = f.getlist('quantities[]'); prices = f.getlist('prices[]')
        tds_value = f.get('tds','')
        subtotal = sum(int(q)*float(p) for q,p in zip(qtys,prices))
        gst      = round(subtotal*0.18,2)
        total    = round(subtotal+gst,2)
        display_id = f.get('display_id','')
        signature_data = None
        file = request.files.get('digital_signature')
        if file and allowed_file(file.filename):
            b = file.read()
            b64 = base64.b64encode(b).decode('ascii')
            signature_data = f"data:{file.mimetype};base64,{b64}"
        payload = {
            "customer_name": customer,
            "phone":         phone,
            "date":          date,
            "address":       address,
            "pan":           pan,
            "email":         email,
            "account_name":  acct,
            "bank_name":     bank,
            "account_no":    acc_no,
            "ifsc":          ifsc,
            "upi":           upi,
            "gstin":         gstin,
            "num_of_items":  len(items),
            "subtotal":      round(subtotal,2),
            "gst":           gst,
            "total":         total,
            "created_at":    datetime.datetime.utcnow().isoformat()+"Z",
            "paid":False,
            "tds":tds_value,
            "display_id":display_id,
            "signature_data": signature_data
        }

        ok, resp = post_data(INVOICES_URL, payload)
        if not ok:
            flash("Error saving invoice","error")
            return redirect(url_for('generate_invoice'))

        inv_id = resp.get('name')
        for i,(d,q,p) in enumerate(zip(items,qtys,prices), start=1):
            it = {
                "description": d,
                "quantity":    int(q),
                "unit_price":  float(p),
                "total_price": int(q)*float(p)
            }
            put_data(f"{INVOICES_URL}/{inv_id}/items/{i}", it)

        flash(f"Invoice #{inv_id} created!","success")
        return redirect(url_for('print_invoice', invoice_id=inv_id))

    return render_template('generate.html', today=datetime.date.today().isoformat())

@app.route('/print/<invoice_id>')
@login_required
def print_invoice(invoice_id):
    inv = get_data(f"{INVOICES_URL}/{invoice_id}")
    if not inv:
        flash(f"Invoice #{invoice_id} not found","error")
        return redirect(url_for('dashboard'))

    raw = get_data(f"{INVOICES_URL}/{invoice_id}/items") or {}
    items = [
        (i.get('description',''), i.get('quantity',0),
         i.get('unit_price',0.0), i.get('total_price',0.0))
        for i in raw.values()
    ]

    subtotal = inv.get('subtotal',0.0)
    gst = inv.get('gst',0.0)
    tot = inv.get('total',0.0)
    gst_amount = inv.get('gst', round(subtotal * 0.18, 2))
    tds_value  = inv.get('tds', round(subtotal * 0.02, 2))
    total      = inv.get('total', round(subtotal + gst_amount - tds_value, 2))
    display_id = inv.get('display_id')
    signature_data = inv.get('signature_data')
    try:
        words = num2words(tot, lang='en_IN')
    except:
        words = num2words(tot, lang='en')
    words = words.replace('point','and').title() + ' Only'

    invoice = (
        invoice_id,
        inv.get('customer_name',''),
        inv.get('phone',''),
        inv.get('date',''),
        len(items),
        round(subtotal,2),
        round(gst,2),
        round(tot,2),
    )

    return render_template(
        'print_invoice.html',
        invoice=invoice,
        items=items,
        invoice_words=words,
        gst_applied=inv.get('gst_applied',False),
        invoice_state=inv.get('state','').lower(),
        gst_cgst=round(inv.get('cgst',0.0),2),
        gst_sgst=round(inv.get('sgst',0.0),2),
        gst_amount=round(inv.get('gst',0.0),2),
        gstin=inv.get('gstin',''),
        tds_value=tds_value,
        address=inv.get('address',''),
        pan=inv.get('pan',''),
        email=inv.get('email',''),
        account_name=inv.get('account_name',''),
        bank_name=inv.get('bank_name',''),
        account_no=inv.get('account_no',''),
        ifsc=inv.get('ifsc',''),
        upi=inv.get('upi',''),
        display_id=display_id,
        signature_data=signature_data
    )

@app.route('/print/<invoice_id>.pdf')
@login_required
def print_invoice_pdf(invoice_id):
    # reuse the HTML you already render above
    html = print_invoice(invoice_id)

    # generate the PDF directly from that HTML
    pdf_bytes = html_to_pdf(html)

    # return it to the browser
    resp = make_response(pdf_bytes)
    resp.headers['Content-Type']        = 'application/pdf'
    resp.headers['Content-Disposition'] = f'inline; filename=invoice_{invoice_id}.pdf'
    return resp


@app.route('/invoices')
@login_required
def view_invoices():
    raw = get_data(INVOICES_URL) or {}
    invoices = []
    for inv_id, inv in raw.items():
        if not isinstance(inv, dict):
            continue
        descs = [
            it.get('description','')
            for it in get_data(f"{INVOICES_URL}/{inv_id}/items").values()
            if it.get('description','')
        ]
        invoices.append({
            'invoice_id'   : str(inv_id),
            'customer_name': inv.get('customer_name',''),
            'description'  : ", ".join(descs),
            'date'         : inv.get('date',''),
            'num_of_items' : inv.get('num_of_items',0),
            'subtotal'     : inv.get('subtotal',0.0),
            'gst'          : inv.get('gst',0.0),
            'total_amount' : inv.get('total',0.0),
            'paid'         : inv.get('paid',False),
            'status'       :'paid' if inv.get('paid',False) else 'not paid',
            'display_id':inv.get('display_id')
        })
    return render_template('invoices.html', invoices=invoices)


@app.route('/paymentsheet', methods=['GET','POST'])
@login_required
def payment_sheet():
    raw = get_data(INVOICES_URL) or {}
    term = request.form.get('search','').lower()
    selected = session.get('payment_ids', [])
    payments = []
    for inv_id in selected:
        inv = raw.get(inv_id)
        if not inv:
            continue
        # optional: also filter by search term
        acct = inv.get('account_name','').lower()
        if term and term not in acct:
            continue

        payments.append({
            'invoice_id': str(inv_id),
            'account_name': inv.get('account_name',''),
            'account_no':   inv.get('account_no',''),
            'ifsc':         inv.get('ifsc',''),
            'pan':          inv.get('pan',''),
            'bank_name':    inv.get('bank_name')
        })

    return render_template('payment_sheet.html', payments=payments)

@app.route('/paymentsheet/download')
@login_required
def download_payment_sheet():
    raw = get_data(INVOICES_URL) or {}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Invoice ID','Account Name','Account Number','IFSC','PAN','Bank Name'])
    for inv_id, inv in raw.items():
        if not isinstance(inv, dict):
            continue
        writer.writerow([
            str(inv_id),
            inv.get('account_name',''),
            inv.get('account_no',''),
            inv.get('ifsc',''),
            inv.get('pan',''),
            inv.get('bank_name')
        ])
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode()),
        mimetype='text/csv',
        as_attachment=True,
        download_name='payment_sheet.csv'
    )
@app.route('/dashboard/calendar/day/<date>/download')
@login_required
def export_day_invoices(date):
    raw = get_data(INVOICES_URL) or {}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'Invoice ID', 'Customer Name', 'Date', 'Description',
        'Number of Items', 'Subtotal', 'GST', 'Total'
    ])

    for inv_id, inv in raw.items():
        if inv.get('date') == date:
            descriptions = []
            items = get_data(f"{INVOICES_URL}/{inv_id}/items") or {}
            for item in items.values():
                desc = item.get('description', '')
                if desc:
                    descriptions.append(desc)

            writer.writerow([
                inv_id,
                inv.get('customer_name', ''),
                inv.get('date', ''),
                ", ".join(descriptions),
                inv.get('num_of_items', 0),
                inv.get('subtotal', 0.0),
                inv.get('gst', 0.0),
                inv.get('total', 0.0)
            ])

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode()),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'invoice_details_{date}.csv'
    )


@app.route('/dashboard/calendar/update_invoice', methods=['POST'])
@login_required
def update_invoice():
    inv_id = request.form['invoice_id']
    field = request.form['field']
    value = request.form['value']

    inv = get_data(f"{INVOICES_URL}/{inv_id}")
    if not inv:
        return jsonify({'success': False, 'message': 'Invoice not found'})

    inv[field] = value
    if put_data(f"{INVOICES_URL}/{inv_id}", inv):
        return jsonify({'success': True})
    return jsonify({'success': False, 'message': 'Update failed'})

@app.route('/dashboard/calendar/delete_invoice/<invoice_id>', methods=['POST'])
@login_required
def delete_invoice_from_calendar(invoice_id):
    resp = requests.delete(f"{INVOICES_URL}/{invoice_id}.json")
    if resp.ok:
        return jsonify({'success': True})
    return jsonify({'success': False})

@app.route('/dashboard/calendar')
@login_required
def dashboard_calendar():
    selected_month = request.args.get('month', datetime.date.today().strftime('%Y-%m'))
    customer_filter = request.args.get('customer', '').lower()
    raw = get_data(INVOICES_URL) or {}

    filtered = {}
    daily_sales = {}
    weekly_sales = defaultdict(float)
    total_sales = 0.0
    total_invoices = 0

    for inv_id, inv in raw.items():
        date = inv.get('date', '')
        if not date.startswith(selected_month):
            continue
        if customer_filter and customer_filter not in inv.get('customer_name', '').lower():
            continue

        filtered[inv_id] = inv
        total_sales += float(inv.get('total', 0))
        total_invoices += 1

        day = date.split('-')[-1].zfill(2)
        daily_sales[day] = daily_sales.get(day, 0) + float(inv.get('total', 0))

        try:
            dt = datetime.datetime.strptime(date, "%Y-%m-%d")
            week_label = f"Week {dt.isocalendar()[1]}"
            weekly_sales[week_label] += float(inv.get('total', 0))
        except:
            pass

    return render_template('dashboard_calendar.html', 
        month=selected_month,
        customer_filter=customer_filter,
        total_sales=round(total_sales, 2),
        total_invoices=total_invoices,
        daily_sales=daily_sales,
        weekly_sales=weekly_sales,
        invoices=filtered)


@app.route('/dashboard/calendar/day/<date>')
@login_required
def dashboard_calendar_day(date):
    raw = get_data(INVOICES_URL) or {}
    day_invoices = []
    for inv_id, inv in raw.items():
        if inv.get('date') == date:
            items = get_data(f"{INVOICES_URL}/{inv_id}/items") or {}
            descriptions = [item.get('description', '') for item in items.values() if item.get('description')]
            inv['description'] = ", ".join(descriptions)
            inv['invoice_id'] = inv_id
            day_invoices.append(inv)
    return jsonify(day_invoices)

@app.route('/dashboard/calendar/chart')
@login_required
def dashboard_calendar_chart():
    selected_month = request.args.get('month', datetime.date.today().strftime('%Y-%m'))
    raw = get_data(INVOICES_URL) or {}
    daily_sales = {}

    for inv in raw.values():
        date = inv.get('date', '')
        if date.startswith(selected_month):
            day = date.split('-')[-1].zfill(2)
            daily_sales[day] = daily_sales.get(day, 0) + float(inv.get('total', 0))

    return jsonify(daily_sales)



@app.route('/search', methods=['GET','POST'])
@login_required
def search_invoice():
    invoices = []
    if request.method == 'POST':
        term = request.form['name'].lower()
        raw  = get_data(INVOICES_URL) or {}
        for inv_id, inv in raw.items():
            # pull out all the item‐descriptions
            items = get_data(f"{INVOICES_URL}/{inv_id}/items") or {}
            descs = [ it.get('description','') for it in items.values() if it.get('description','') ]
            description = ", ".join(descs)
            
            # match on either customer name *or* description
            if (term in inv.get('customer_name','').lower()
                or term in description.lower()):
                
                invoices.append({
                    'invoice_id':    inv_id,
                    'display_id':    inv.get('display_id', inv_id),
                    'customer_name': inv.get('customer_name',''),
                    'description':   description,
                    'date':          inv.get('date',''),
                    'num_of_items':  inv.get('num_of_items',0),
                    'subtotal':      inv.get('subtotal',0.0),
                    'gst':           inv.get('gst',0.0),
                    'total_amount':  inv.get('total',0.0),
                    'paid':          inv.get('paid', False)
                })

    return render_template('invoices.html', invoices=invoices)

@app.route('/invoice/<invoice_id>/delete', methods=['POST'])
@login_required
def delete_invoice(invoice_id):
    resp = requests.delete(f"{INVOICES_URL}/{invoice_id}.json")
    if resp.ok:
        flash(f"Deleted invoice #{invoice_id}","success")
    else:
        flash(f"Error deleting invoice #{invoice_id}","error")
    return redirect(url_for('view_invoices'))

@app.route('/invoice/<invoice_id>/update_status', methods=['POST'])
@login_required
def update_status(invoice_id):
    new_status = request.form.get('status')
    inv = get_data(f"{INVOICES_URL}/{invoice_id}")
    if not inv:
        flash("Invoice not found", "error")
        return redirect(url_for('view_invoices'))

    # flip the boolean
    inv['paid'] = (new_status == 'paid')
    if put_data(f"{INVOICES_URL}/{invoice_id}", inv):
        flash(f"Invoice #{invoice_id} marked {new_status.replace('_',' ').title()}", "success")
    else:
        flash("Couldn’t update status", "error")
    return redirect(url_for('view_invoices'))

@app.route('/select_payments', methods=['POST'])
@login_required
def select_payments():
    # get the ticked invoice IDs
    selected = request.form.getlist('selected_ids')
    # store in session (so it survives across requests)
    session['payment_ids'] = selected
    flash(f"{len(selected)} invoice(s) added to Payment Sheet", "success")
    return redirect(url_for('view_invoices'))


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5173, debug=True)
