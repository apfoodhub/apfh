"""Leslie invoice forwarder: Yahoo -> Gmail (runs on GitHub Actions every 15 min).
Finds Yahoo emails whose subject contains "SALES INVOICE", re-sends each one ONCE from the same Yahoo account
to the Gmail address as "Fwd: SALES INVOICE ..." with the original attachments, so the Crew app picks it up
exactly like a hand-forwarded invoice. Zendesk (Dec 2026): ticket emails from Franchisee Care are only READ (never re-sent —
sending a batch from Yahoo got the account flagged) and posted to the Crew app (ZD_HOOK_URL + ZD_HOOK_KEY). Secrets: YAHOO_USER, YAHOO_APP_PASSWORD, FORWARD_TO (GitHub repo secrets).
"""
import email, hashlib, html, imaplib, json, os, re, smtplib, sys, time, datetime, urllib.request
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import formatdate, make_msgid

STATE = os.environ.get('STATE_FILE', 'forwarded.txt')   # scrambled Message-IDs already forwarded (kept in the repo)
LOOKBACK_DAYS = 3
MAX_SENDS = 5          # Yahoo safety: at most 5 forwards per run, a few seconds apart
PAUSE_HOURS = 6        # Yahoo safety: after a send error, no sending for 6 hours (no retry storm)
ZD_LOOKBACK_DAYS = 7
KEEP = 1000

def hdr(v):
    try: return str(make_header(decode_header(v or '')))
    except Exception: return v or ''

def text_body(msg):
    for part in msg.walk():
        if part.get_content_type() == 'text/plain' and not part.get_filename():
            try: return part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', 'replace')
            except Exception: pass
    return ''

def any_body(msg):
    t = text_body(msg)
    if t: return t
    for part in msg.walk():                                    # HTML-only email: crude tags-off text
        if part.get_content_type() == 'text/html' and not part.get_filename():
            try:
                h = part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', 'replace')
                h = re.sub(r'(?is)<(script|style).*?</\1>', ' ', h); h = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</tr>', '\n', h)
                return html.unescape(re.sub(r'<[^>]+>', ' ', h))
            except Exception: pass
    return ''

def zd_ticket(msg):
    raw = ' '.join((p.get_payload(decode=True) or b'').decode('utf-8', 'replace') for p in msg.walk() if p.get_content_maintype() == 'text' and not p.get_filename())
    m = re.search(r'#\s?(\d{5,8})', hdr(msg.get('Subject'))) or re.search(r'\(#(\d{5,8})\)|requests/(\d{5,8})|#(\d{5,8})', raw)
    return next((g for g in m.groups() if g), '') if m else ''

def zendesk_updates(im, done):
    """READ ONLY: Zendesk ticket emails in INBOX -> the Crew app. Nothing is sent from Yahoo."""
    url, key = os.environ.get('ZD_HOOK_URL'), os.environ.get('ZD_HOOK_KEY')
    if not (url and key): print('Zendesk: waiting for the ZD_HOOK_URL / ZD_HOOK_KEY secrets — skipped.'); return []
    if im.select('INBOX', readonly=True)[0] != 'OK': return []
    since = (datetime.date.today() - datetime.timedelta(days=ZD_LOOKBACK_DAYS)).strftime('%d-%b-%Y')
    typ, data = im.search(None, f'(SINCE {since} OR FROM "zendesk" BODY "franchiseecare.zendesk.com")')
    items = []
    for i in (data[0].split() if typ == 'OK' else []):
        typ, raw = im.fetch(i, '(BODY.PEEK[])')               # PEEK: leaves read/unread as it was
        if typ != 'OK' or not raw or not raw[0]: continue
        msg = email.message_from_bytes(raw[0][1])
        raw_mid = (msg.get('Message-ID') or '').strip()
        k = 'z' + hashlib.sha256(raw_mid.encode()).hexdigest()[:19] if raw_mid else ''
        if not k or k in done or not zd_ticket(msg): continue
        try: t = email.utils.parsedate_to_datetime(msg.get('Date')).isoformat()
        except Exception: t = ''
        items.append({'k': k, 's': hdr(msg.get('Subject')), 'b': any_body(msg)[:6000], 't': t})
        if len(items) >= 30: break
    if not items: return []
    req = urllib.request.Request(url + ('&' if '?' in url else '?') + 'zdhook=1', data=json.dumps({'key': key, 'items': items}).encode(),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=60) as r: res = json.loads(r.read().decode('utf-8', 'replace') or '{}')
    except Exception as e:
        code = getattr(e, 'code', '')   # status only — the link and key are never printed (public log)
        print(f"Zendesk: the app did not answer ({type(e).__name__} {code}; link ends with /exec: {url.rstrip('/').endswith('/exec')}) — will try again next run."); return []
    if not res.get('ok'): print('Zendesk: the app refused (' + str(res.get('error', '?')) + ').'); return []
    print(f"Zendesk: {len(items)} email(s) read, {res.get('applied', 0)} applied, {res.get('filled', 0)} ticket number(s) filled.")   # counts only (public log)
    return res.get('done') or []

def build_forward(orig, sender, to):
    subj = hdr(orig.get('Subject')).strip()
    fsubj = 'Fwd: ' + subj if subj.upper().startswith('SALES INVOICE') else 'Fwd: SALES INVOICE - ' + subj
    m = EmailMessage()
    m['From'], m['To'], m['Subject'] = sender, to, fsubj
    m['Date'], m['Message-ID'] = formatdate(localtime=True), make_msgid()
    m.set_content('---------- Forwarded message ---------\n'
                  f"From: {hdr(orig.get('From'))}\nDate: {orig.get('Date', '')}\nSubject: {subj}\nTo: {hdr(orig.get('To'))}\n\n"
                  + text_body(orig))
    n = 0
    for part in orig.walk():
        fn = part.get_filename()
        if not fn or part.is_multipart(): continue
        data = part.get_payload(decode=True)
        if data is None: continue
        mt, _, st = (part.get_content_type() or 'application/octet-stream').partition('/')
        m.add_attachment(data, maintype=mt, subtype=st or 'octet-stream', filename=hdr(fn)); n += 1
    return m, n

def main():
    user, pw, to = os.environ.get('YAHOO_USER'), os.environ.get('YAHOO_APP_PASSWORD'), os.environ.get('FORWARD_TO')
    if not (user and pw and to): print('Waiting for the YAHOO_APP_PASSWORD secret — nothing done.'); return
    if os.environ.get('TEST_SEND'):                         # one-time check that sending works (the app ignores this subject)
        t = EmailMessage(); t['From'], t['To'], t['Subject'] = user, to, 'Leslie forwarder test'
        t['Date'] = formatdate(localtime=True); t.set_content('Test from the Leslie invoice forwarder on GitHub. Sending works. You can delete this email.')
        with smtplib.SMTP_SSL('smtp.mail.yahoo.com', 465) as s_: s_.login(user, pw); s_.send_message(t)
        print('TEST SEND: test email sent.'); return
    only_from = [x.strip().lower() for x in (os.environ.get('ONLY_FROM') or '').split(',') if x.strip()]
    first_run = not os.path.exists(STATE)
    count_only = int(os.environ.get('COUNT_ONLY_DAYS') or 0)   # check: count matches over N days, send nothing
    done = open(STATE).read().split() if not first_run else []
    pause = max([float(x[6:]) for x in done if x.startswith('PAUSE:')] or [0]); done = [x for x in done if not x.startswith('PAUSE:')]
    since = (datetime.date.today() - datetime.timedelta(days=count_only or LOOKBACK_DAYS)).strftime('%d-%b-%Y')
    folders = [f.strip() for f in (os.environ.get('FOLDERS') or 'INBOX,Leslie PO').split(',') if f.strip()]
    im = imaplib.IMAP4_SSL('imap.mail.yahoo.com', 993); im.login(user, pw)
    ids, todo, seen_now = [], [], set()
    for folder in folders:                                 # Leslie invoices are filed in "Leslie PO" by a Yahoo rule
        if im.select('"%s"' % folder, readonly=True)[0] != 'OK': continue
        typ, data = im.search(None, f'(SINCE {since} SUBJECT "SALES INVOICE")')
        fids = data[0].split() if typ == 'OK' else []
        ids += fids
        for i in fids:
            typ, raw = im.fetch(i, '(BODY.PEEK[])')       # PEEK: leaves read/unread in Yahoo as it was
            if typ != 'OK' or not raw or not raw[0]: continue
            msg = email.message_from_bytes(raw[0][1])
            raw_mid = (msg.get('Message-ID') or '').strip()
            mid = hashlib.sha256(raw_mid.encode()).hexdigest()[:20] if raw_mid else ''   # public repo: never store the real ID
            subj = hdr(msg.get('Subject')).strip().upper()
            if not mid or mid in done or mid in seen_now or subj.startswith(('FWD', 'FW:', 'RE:')): continue
            if not any(p.get_filename() for p in msg.walk() if not p.is_multipart()): continue   # an invoice always has its file attached
            frm = hdr(msg.get('From')).lower()
            if only_from and not any(x in frm for x in only_from): continue                       # optional: Leslie's address(es) only
            seen_now.add(mid); todo.append((mid, msg))
    zd_done = []
    if not count_only and not first_run:
        try: zd_done = zendesk_updates(im, done)
        except Exception as e: print('Zendesk: skipped (' + type(e).__name__ + ')')
    im.logout()
    done += [k for k in zd_done if k not in done]
    if count_only:
        print(f'COUNT ONLY: {len(ids)} "SALES INVOICE" email(s) in {count_only} days, {len(todo)} would be forwarded (new, with attachment). Nothing sent.'); return
    if first_run:                                          # first run only records what is already there
        open(STATE, 'w').write('\n'.join(mid for mid, _ in todo) + '\n')
        print(f'First run: recorded {len(todo)} existing invoice email(s), nothing sent.'); return
    sent, err = 0, ''
    def save():
        keep = done[-KEEP:] + (['PAUSE:%d' % pause] if pause > time.time() else [])
        open(STATE, 'w').write('\n'.join(keep) + ('\n' if keep else ''))
    if todo and pause > time.time():
        print(f'Sending paused after a Yahoo error until {datetime.datetime.fromtimestamp(pause, datetime.timezone.utc):%H:%M} UTC — {len(todo)} invoice(s) wait, nothing sent.')
    elif todo:
        try:
            with smtplib.SMTP_SSL('smtp.mail.yahoo.com', 465, timeout=60) as s:
                s.login(user, pw)
                for mid, msg in todo[:MAX_SENDS]:
                    if sent: time.sleep(4)
                    fwd, n = build_forward(msg, user, to)
                    s.send_message(fwd); done.append(mid); sent += 1; save()   # saved after each one: a later error never re-sends it
                    print(f'Forwarded 1 invoice email ({n} attachment(s))')   # no subject in public logs
        except Exception as e:
            err = type(e).__name__; pause = time.time() + PAUSE_HOURS * 3600
            print(f'Yahoo refused sending ({err}) — sending paused {PAUSE_HOURS} h so Yahoo is not asked again and again. Invoices wait, none lost.')
        if len(todo) > MAX_SENDS and not err: print(f'{len(todo) - MAX_SENDS} more invoice(s) go on the next run (max {MAX_SENDS} per run).')
    save()
    print(f'Done: {sent} forwarded, {len(ids)} invoice email(s) seen in the last {LOOKBACK_DAYS} days.')

if __name__ == '__main__':
    main()
