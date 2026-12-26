"""One-time check (public log = counts only): where are Leslie emails in Yahoo, and how are their subjects shaped?"""
import imaplib, os, re, datetime, email
from email.header import decode_header, make_header
im = imaplib.IMAP4_SSL('imap.mail.yahoo.com', 993); im.login(os.environ['YAHOO_USER'], os.environ['YAHOO_APP_PASSWORD'])
since = (datetime.date.today() - datetime.timedelta(days=10)).strftime('%d-%b-%Y')
typ, boxes = im.list()
for b in boxes or []:
    name = b.decode().split(' "/" ')[-1].strip().strip('"')
    if im.select('"%s"' % name, readonly=True)[0] != 'OK': continue
    t1, d1 = im.search(None, f'(SINCE {since} FROM "leslie")')
    t2, d2 = im.search(None, f'(SINCE {since} SUBJECT "INVOICE")')
    n1 = len(d1[0].split()) if t1 == 'OK' else 0; n2 = len(d2[0].split()) if t2 == 'OK' else 0
    shapes = {}
    for i in (d1[0].split() if n1 else [])[:40]:
        h = email.message_from_bytes(im.fetch(i, '(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])')[1][0][1])
        subj = str(make_header(decode_header(h.get('Subject') or ''))).upper()
        frm = re.sub(r'.*@', '@', str(make_header(decode_header(h.get('From') or ''))).strip('> ').lower())
        key = ('has SALES INVOICE' if 'SALES INVOICE' in subj else 'has INVOICE' if 'INVOICE' in subj else 'AUDIT' if 'AUDIT' in subj else 'other') + ' · from ' + frm
        shapes[key] = shapes.get(key, 0) + 1
    if n1 or n2: print(f'[{name}] from-leslie(10d)={n1}  subject-INVOICE(10d)={n2}  {shapes}')
im.logout(); print('diag done')
