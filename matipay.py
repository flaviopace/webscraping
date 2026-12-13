import os
import sys
import json
import collections
import datetime
import itertools
from zoneinfo import ZoneInfo
import tempfile
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
import requests
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import MaxNLocator
from bs4 import BeautifulSoup
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes


JSON_FILE = 'config.json'
BASE_URL  = 'https://vendingapp.matipay.com'
APP_ROOT  = '/smart-vending-webapp'
LOCAL_TZ  = ZoneInfo('Europe/Rome')

telegramcmd = {
    "oggi"         : "today",
    "ieri"         : "yesterday",
    "ultimi7gg"    : "last7",
    "ultimi30gg"   : "last30",
    "questomese"   : "thismonth",
    "mescorso"     : "lastmonth",
}

def load_config():
    with open(os.path.join(sys.path[0], JSON_FILE)) as f:
        return json.load(f)

def getMatiPayCredentials():
    conf = load_config()
    return conf['matipay']['user'], conf['matipay']['pass'], conf['matipay']['hostname']

def getBotConfig():
    conf = load_config()
    return conf['matipay_bot_config']['token_id'], conf['matipay_bot_config']['channel_id']

def getMachineNames():
    conf = load_config()
    return conf.get('matipay_machine_names', {})

def getEmailConfig():
    conf = load_config()
    c = conf['email_config']
    return c['sender'], c['app_password'], c['recipients']


def send_email(graph_path, text):
    sender, app_password, recipients = getEmailConfig()
    today = datetime.date.today().strftime('%d/%m/%Y')

    msg = MIMEMultipart()
    msg['From']    = sender
    msg['To']      = ', '.join(recipients)
    msg['Subject'] = 'Incasso distributori - {}'.format(today)

    msg.attach(MIMEText(text, 'plain'))

    with open(graph_path, 'rb') as f:
        img = MIMEImage(f.read(), name='incasso_7gg.png')
    msg.attach(img)

    with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
        server.login(sender, app_password)
        server.sendmail(sender, recipients, msg.as_string())
    print('Email sent to', recipients)


def date_range(period):
    today = datetime.date.today()
    if period == 'today':
        return today, today
    elif period == 'yesterday':
        d = today - datetime.timedelta(days=1)
        return d, d
    elif period == 'last7':
        return today - datetime.timedelta(days=6), today
    elif period == 'last30':
        return today - datetime.timedelta(days=29), today
    elif period == 'thismonth':
        first = today.replace(day=1)
        return first, today
    elif period == 'lastmonth':
        last = today.replace(day=1) - datetime.timedelta(days=1)
        first = last.replace(day=1)
        return first, last
    return today, today


def api_time_window(date_from, date_to):
    """Italian calendar days -> transactionTimeMin/Max for the transactions API.

    The API reads both bounds as UTC, while the reports count Italian days.
    Passing local midnight as-is would shift the window to start at 01:00
    (02:00 in summer), so the 23:30 report never saw after-midnight sales.
    """
    start = datetime.datetime.combine(date_from, datetime.time(0, 0, 0), LOCAL_TZ)
    end = datetime.datetime.combine(date_to, datetime.time(23, 59, 59), LOCAL_TZ)
    fmt = '%Y-%m-%d %H:%M:%S'
    utc = datetime.timezone.utc
    return start.astimezone(utc).strftime(fmt), end.astimezone(utc).strftime(fmt)


class MatiPayAPI:

    def __init__(self, username, password):
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'Mozilla/5.0'})
        self._login(username, password)

    def _login(self, username, password):
        resp = self.session.get(BASE_URL + APP_ROOT + '/login')
        soup = BeautifulSoup(resp.text, 'html.parser')
        csrf_meta = soup.find('meta', {'id': '_csrf'})
        csrf = csrf_meta['content'] if csrf_meta else ''

        resp = self.session.post(
            BASE_URL + APP_ROOT + '/j_spring_security_check',
            data={'username': username, 'password': password, '_csrf': csrf},
            allow_redirects=True,
        )
        if 'login' in resp.url:
            raise Exception('Login failed — check credentials in config.json')
        print('Logged in:', resp.url)

    def get_transactions(self, serial_number, pv_cod, date_from, date_to,
                         transaction_table='CASH'):
        """Fetch all pages of CASH transactions and return only PURCHASE (Acquisto) ones."""
        time_min, time_max = api_time_window(date_from, date_to)
        params = [
            ('vmSerialNumber',     serial_number),
            ('pvCod',              pv_cod),
            ('transactionTable',   transaction_table),
            ('transactionTimeMin', time_min),
            ('transactionTimeMax', time_max),
            ('orderBy',            'TRANSACTION_TIME'),
            ('orderType',          'DESC'),
            ('page',               1),
        ]
        all_items = []

        while True:
            resp = self.session.get(
                BASE_URL + APP_ROOT + '/vm-details/transactions/list',
                params=params,
            )
            resp.raise_for_status()
            data = resp.json()

            items = data.get('list', [])
            all_items.extend(items)

            total = data.get('totalItems', 0)
            if len(all_items) >= total or not items:
                break
            params = [(k, v) for k, v in params if k != 'page']
            params.append(('page', len(all_items) // (data.get('pageSize') or 20) + 1))

        # Filter client-side: keep only "Acquisto - cash" (transactionType == PURCHASE)
        return [t for t in all_items if t.get('transactionType') == 'PURCHASE']

    def get_machines(self):
        """Return list of all vending machines as dicts with vmSerialNumber and pvCod."""
        all_items = []
        page = 1
        while True:
            resp = self.session.get(
                BASE_URL + APP_ROOT + '/vm/list',
                params={'page': page, 'orderBy': 'VM_SERIAL_NUMBER', 'orderType': 'ASC'},
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get('list', [])
            all_items.extend(items)
            if len(all_items) >= data.get('totalItems', 0) or not items:
                break
            page += 1
        return [{'sn': m['vmSerialNumber'], 'pv': m['pvCod']} for m in all_items]

    def get_failed_transactions(self, serial_number, pv_cod, date_from, date_to):
        """Fetch all CASH transactions and return only the sales that failed.

        When a product is not dispensed the portal logs a REFUND (Rimborso) with its
        product and slot, and no PURCHASE. Its status is APPROVED like any other row,
        so filtering on the status alone never finds these.
        """
        time_min, time_max = api_time_window(date_from, date_to)
        params = [
            ('vmSerialNumber',     serial_number),
            ('pvCod',              pv_cod),
            ('transactionTable',   'CASH'),
            ('transactionTimeMin', time_min),
            ('transactionTimeMax', time_max),
            ('orderBy',            'TRANSACTION_TIME'),
            ('orderType',          'DESC'),
            ('page',               1),
        ]
        all_items = []
        while True:
            resp = self.session.get(
                BASE_URL + APP_ROOT + '/vm-details/transactions/list',
                params=params,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get('list', [])
            all_items.extend(items)
            total = data.get('totalItems', 0)
            if len(all_items) >= total or not items:
                break
            params = [(k, v) for k, v in params if k != 'page']
            params.append(('page', len(all_items) // (data.get('pageSize') or 20) + 1))
        return [t for t in all_items
                if t.get('transactionType') == 'REFUND'
                or t.get('transactionStatus') in ('DENIED', 'INVALID', 'PENDING')]

    def get_failed_slots(self, period='today'):
        """Return {sn: [slot, ...]}, one entry per failed sale, only for machines that had any."""
        date_from, date_to = date_range(period)
        failed = {}
        for m in self.get_machines():
            slots = [str(t.get('vmSelectionConverted') or '?') for t in
                     self.get_failed_transactions(m['sn'], m['pv'], date_from, date_to)]
            if slots:
                failed[m['sn']] = slots
        return failed

    def get_daily_total(self, serial_number, pv_cod, period='today'):
        date_from, date_to = date_range(period)
        transactions = self.get_transactions(serial_number, pv_cod, date_from, date_to)
        total = sum(float(t.get('amount', 0) or 0) for t in transactions)
        return round(total, 2), len(transactions)

    def get_failed_total(self, serial_number, pv_cod, period='today'):
        date_from, date_to = date_range(period)
        failed = self.get_failed_transactions(serial_number, pv_cod, date_from, date_to)
        return len(failed)

    def get_monthly_trend(self):
        """Return monthly trend data from dashboard: {months: [...], qty: [...], amount: [...]}"""
        resp = self.session.get(
            BASE_URL + APP_ROOT + '/dashboard/get-graph',
            params={'graphType': 'VEND_GRAPH'},
        )
        resp.raise_for_status()
        data = resp.json()
        return {
            'months': data['xAxis'],
            'qty':    data['yAxis'][0],
            'amount': data['yAxis'][1],
        }

    def get_all_machines_total(self, period='today'):
        """Return totals for every machine as a list of (sn, total, count, failed)."""
        results = []
        for m in self.get_machines():
            total, count = self.get_daily_total(m['sn'], m['pv'], period)
            failed = self.get_failed_total(m['sn'], m['pv'], period)
            results.append((m['sn'], total, count, failed))
        return results

    def get_week_over_week(self):
        """Return {sn: (this_week_total, last_week_total)} for each machine."""
        today = datetime.date.today()
        this_week_from = today - datetime.timedelta(days=6)
        last_week_from = today - datetime.timedelta(days=13)
        last_week_to   = today - datetime.timedelta(days=7)
        results = {}
        for m in self.get_machines():
            this_week = self.get_transactions(m['sn'], m['pv'], this_week_from, today)
            last_week = self.get_transactions(m['sn'], m['pv'], last_week_from, last_week_to)
            results[m['sn']] = (
                round(sum(float(t.get('amount', 0) or 0) for t in this_week), 2),
                round(sum(float(t.get('amount', 0) or 0) for t in last_week), 2),
            )
        return results

    def get_daily_breakdown(self, days=7):
        """Return {sn: [(date, total), ...]} for each machine over the last N days."""
        today = datetime.date.today()
        machines = self.get_machines()
        breakdown = {}
        for m in machines:
            daily = []
            for i in range(days - 1, -1, -1):
                day = today - datetime.timedelta(days=i)
                transactions = self.get_transactions(m['sn'], m['pv'], day, day)
                total = round(sum(float(t.get('amount', 0) or 0) for t in transactions), 2)
                daily.append((day, total))
            breakdown[m['sn']] = daily
        return breakdown

    def get_slot_and_hourly(self, period='last7'):
        """Aggregate sales by physical slot (vmSelectionConverted) and by hour of day.

        Returns (per_slot, per_hour):
          per_slot[sn] = list of {slot, code, qty, revenue} sorted by qty desc
          per_hour     = Counter {hour(0-23): n_sales} across all machines
        """
        date_from, date_to = date_range(period)
        per_slot = {}
        per_hour = collections.Counter()
        for m in self.get_machines():
            slots = {}
            for t in self.get_transactions(m['sn'], m['pv'], date_from, date_to):
                slot = str(t.get('vmSelectionConverted') or '?')
                code = str(t.get('productCode') or '?')
                row = slots.setdefault((slot, code), {
                    'slot': slot, 'code': code, 'qty': 0, 'revenue': 0.0})
                row['qty'] += 1
                row['revenue'] += float(t.get('amount') or 0)
                ts = t.get('transactionTime')
                if ts:
                    per_hour[datetime.datetime.fromtimestamp(ts / 1000, LOCAL_TZ).hour] += 1
            per_slot[m['sn']] = sorted(slots.values(), key=lambda r: r['qty'], reverse=True)
        return per_slot, per_hour

    def get_vat_breakdown(self, period='lastmonth'):
        """Sales split by VAT rate over a period, with taxable amount and VAT.

        Returns {'rows': [{'rate', 'taxable', 'vat', 'total'}], 'no_rate': float,
                 'total': float, 'count': int}. 'no_rate' is the revenue from
        products with no VAT rate set in the portal; 'total' includes it.

        Computed from the transactions, which carry each product's VAT rate.
        The portal's own sales reports are not usable here: the old one now
        returns an empty body, and the new one leaves out the current day,
        which the end-of-month report always includes.
        """
        date_from, date_to = date_range(period)
        by_rate = collections.Counter()
        count = 0
        for m in self.get_machines():
            for t in self.get_transactions(m['sn'], m['pv'], date_from, date_to):
                by_rate[t.get('productIva') or None] += float(t.get('amount') or 0)
                count += 1

        no_rate = round(by_rate.pop(None, 0.0), 2)
        rows = []
        for rate, total in by_rate.items():
            total = round(total, 2)
            taxable = round(total / (1 + float(rate) / 100), 2)
            rows.append({'rate': '{:g}'.format(float(rate)), 'taxable': taxable,
                         'vat': round(total - taxable, 2), 'total': total})
        return {'rows': sorted(rows, key=lambda r: float(r['rate']), reverse=True),
                'no_rate': no_rate,
                'total': round(sum(r['total'] for r in rows) + no_rate, 2),
                'count': count}

    def get_notifications(self):
        """Fetch all notifications (faults, sold-out, credit, etc.)."""
        resp = self.session.get(
            BASE_URL + APP_ROOT + '/notifications/list',
            params={'page': 1},
        )
        resp.raise_for_status()
        return resp.json()

    def get_realtime(self):
        """Live fleet status from the portal dashboard (operational / offline / in alarm).

        The endpoint echoes `totalActive` back in the OPERATIONAL card, so it is fed
        the portal's own MHT_ACTIVE counter, exactly as the dashboard does.
        Returns {card_id: value}, e.g. {'OPERATIONAL': '2/2', 'OFFLINE': '0', 'ALERT': '0'}.
        """
        resp = self.session.get(
            BASE_URL + APP_ROOT + '/dashboard/statistic-multi-counter',
            params={'counterType': 'MHT_ACTIVE'},
        )
        resp.raise_for_status()
        total_active = resp.json()['data']['total']

        resp = self.session.get(
            BASE_URL + APP_ROOT + '/dashboard/realtime',
            params={'context': 'vending', 'totalActive': total_active},
        )
        resp.raise_for_status()
        return {c['id']: c['value'] for c in resp.json()['data']['cards']}

    def get_fleet_sales(self, date_from, date_to):
        """(revenue, sales count) of all machines over a date range."""
        revenue, count = 0.0, 0
        for m in self.get_machines():
            transactions = self.get_transactions(m['sn'], m['pv'], date_from, date_to)
            revenue += sum(float(t.get('amount', 0) or 0) for t in transactions)
            count += len(transactions)
        return round(revenue, 2), count

    def get_week_performance(self):
        """Sales of the last 7 full days and of the 7 days before.

        The week ends yesterday so both weeks are complete (on Sunday: Sun–Sat).
        Returns (date_from, date_to, this_week, prev_week); weeks are (revenue, count).
        """
        date_to = datetime.date.today() - datetime.timedelta(days=1)
        date_from = date_to - datetime.timedelta(days=6)
        week = datetime.timedelta(days=7)
        return (date_from, date_to,
                self.get_fleet_sales(date_from, date_to),
                self.get_fleet_sales(date_from - week, date_to - week))


def build_monthly_trend_graph(trend):
    """Build a dual-axis bar+line chart of monthly sales trend, return path to temp PNG."""
    months  = trend['months']
    amounts = trend['amount']
    qtys    = trend['qty']

    x = range(len(months))
    _, ax1 = plt.subplots(figsize=(10, 5))

    bars = ax1.bar(x, amounts, color='#2196F3', alpha=0.85, label='Incasso (€)')
    for bar, val in zip(bars, amounts):
        if val > 0:
            ax1.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.5,
                     '€{:.0f}'.format(val), ha='center', va='bottom', fontsize=9)

    ax2 = ax1.twinx()
    ax2.plot(list(x), qtys, color='#FF9800', marker='o', linewidth=2, label='Vendite (n)')
    for xi, val in zip(x, qtys):
        if val > 0:
            ax2.text(xi, val + 0.3, '{:.0f}'.format(val),
                     ha='center', va='bottom', fontsize=8, color='#FF9800')

    ax1.set_xticks(list(x))
    ax1.set_xticklabels(months)
    ax1.set_ylabel('Incasso (€)', color='#2196F3')
    ax2.set_ylabel('Vendite (n)', color='#FF9800')
    ax1.set_title('Andamento mensile - Tutti i distributori')
    ax1.yaxis.grid(True, linestyle='--', alpha=0.4)
    ax1.set_axisbelow(True)

    lines1, labels1 = ax1.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax1.legend(lines1 + lines2, labels1 + labels2, loc='upper left')

    plt.tight_layout()
    tmp = tempfile.NamedTemporaryFile(suffix='.png', delete=False)
    plt.savefig(tmp.name, dpi=150)
    plt.close()
    return tmp.name


def euro(amount):
    """Italian currency format: 1.234,50 €"""
    return '{:,.2f}'.format(amount).replace(',', '_').replace('.', ',').replace('_', '.') + ' €'


def build_graph(breakdown):
    """Daily cash per machine plus the running total of the period, return path to temp PNG file."""
    names = getMachineNames()
    days = [d for d, _ in next(iter(breakdown.values()))]
    it_days = ['Lun', 'Mar', 'Mer', 'Gio', 'Ven', 'Sab', 'Dom']
    day_labels = ['{}\n{}'.format(it_days[d.weekday()], d.strftime('%d/%m')) for d in days]

    series = [(names.get(sn, sn), [t for _, t in daily]) for sn, daily in breakdown.items()]
    running = list(itertools.accumulate(sum(day) for day in zip(*(v for _, v in series))))
    total = running[-1]

    colors = ['#257de0', '#f47230', '#00b894', '#f2a600']
    ink, muted = '#191919', '#666666'
    x = range(len(days))

    def short(v):
        # Whole euros, but never a misleading "€0" for a few cents
        return '€{:.2f}'.format(v).replace('.', ',') if 0 < v < 1 else '€{}'.format(int(v + 0.5))

    def label(ax, pos, v, text, dy, dx=0, ha='center', **style):
        # va='bottom' keeps the white box, which hides the grid, off the mark below it
        ax.annotate(text, (pos, v), (dx, dy), textcoords='offset points', ha=ha, va='bottom',
                    fontweight='bold', color=ink, bbox=dict(fc='white', ec='none', pad=1), **style)

    def clean(ax, top, ticks):
        ax.set_ylim(0, top or 1)
        ax.yaxis.set_major_locator(MaxNLocator(ticks, integer=True))
        ax.yaxis.grid(True, color='#e6e6e6', linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ('top', 'right', 'left'):
            ax.spines[side].set_visible(False)
        ax.spines['bottom'].set_color('#bbbbbb')
        ax.tick_params(length=0, labelsize=11)
        ax.tick_params(axis='y', labelcolor=muted)
        ax.set_xticks(list(x))

    fig, (ax, ax_total) = plt.subplots(
        2, 1, figsize=(10, 7.2), gridspec_kw={'height_ratios': [3, 1.7], 'hspace': 0.42})

    # Top: one bar per machine per day
    step = min(0.42, 0.84 / len(series))
    step_pt = step * 659 / len(days)     # the plot is 659pt wide
    for idx, (name, values) in enumerate(series):
        xs = [xi + (idx - (len(series) - 1) / 2) * step for xi in x]
        ax.bar(xs, values, width=step - 0.02, label=name, color=colors[idx % len(colors)])
        for pos, v in zip(xs, values):
            if v > 0:
                # 13pt, or less for long values so that neighbours stay 5pt apart
                # (bold characters are 0.7em wide, the comma 0.4em)
                text = short(v)
                size = min(13, (step_pt - 5) / (0.7 * len(text) - 0.3 * text.count(',')))
                label(ax, pos, v, text, 1.5, fontsize=size)
    clean(ax, max(max(v) for _, v in series) * 1.18, 5)
    ax.set_xlim(-0.5, len(days) - 0.5)
    ax.set_xticklabels(day_labels, color=ink)

    # Bottom: running total, on its own scale, ending at the total of the period
    ax_total.fill_between(x, running, color=ink, alpha=0.08, linewidth=0)
    ax_total.plot(x, running, color=ink, linewidth=2, marker='o', markersize=8,
                  markeredgecolor='white', markeredgewidth=2, clip_on=False, zorder=4)
    for pos, v in list(zip(x, running))[:-1]:
        # Up and to the left of its point: a running total only rises, so its line never gets there
        label(ax_total, pos, v, short(v), 7, dx=3, ha='right', fontsize=12)
    label(ax_total, x[-1], total, euro(total), 7, fontsize=16)
    clean(ax_total, total * 1.35, 3)
    ax_total.set_xlim(ax.get_xlim())
    ax_total.set_xticklabels([])
    ax_total.set_title('Totale accumulato giorno dopo giorno', loc='left',
                       fontsize=11, color=muted, pad=8)

    fig.text(0.06, 0.965, 'Ultimi {} giorni: {}'.format(len(days), euro(total)),
             fontsize=18, fontweight='bold', color=ink, va='top')
    fig.text(0.06, 0.913, '   ·   '.join('{} {}'.format(n, euro(sum(v))) for n, v in series),
             fontsize=11, color=muted, va='top')
    fig.legend(*ax.get_legend_handles_labels(), loc='upper right', bbox_to_anchor=(0.975, 0.965),
               ncol=len(series), frameon=False, fontsize=11)
    fig.subplots_adjust(left=0.06, right=0.975, bottom=0.04, top=0.85)

    tmp = tempfile.NamedTemporaryFile(suffix='.png', delete=False)
    fig.savefig(tmp.name, dpi=150)
    plt.close(fig)
    return tmp.name


def format_report(results, period):
    label = {
        'today'    : 'Oggi',
        'yesterday': 'Ieri',
        'last7'    : 'Ultimi 7 giorni',
        'last30'   : 'Ultimi 30 giorni',
        'thismonth': 'Questo mese',
        'lastmonth': 'Mese scorso',
    }.get(period, period)

    date_from, date_to = date_range(period)
    if date_from == date_to:
        date_str = date_from.strftime('%d/%m/%Y')
    else:
        date_str = '{} – {}'.format(date_from.strftime('%d/%m'), date_to.strftime('%d/%m/%Y'))

    names = getMachineNames()
    grand_total = 0.0
    grand_count = 0
    grand_failed = 0
    rows = []
    for sn, total, count, failed in results:
        rows.append((names.get(sn, sn), count, total, failed))
        grand_total += total
        grand_count += count
        grand_failed += failed

    # Dynamic column widths
    col1 = max(len(r[0]) for r in rows) + 1
    col1 = max(col1, len('Macchina'))
    sep = '─' * (col1 + 22)

    table  = '{:<{}} {:>7}  {:>9}  {}\n'.format('Macchina', col1, 'Vendite', 'Incasso', 'Errori')
    table += sep + '\n'
    for name, count, total, failed in rows:
        err = '⚠️ {}'.format(failed) if failed > 0 else '  -'
        table += '{:<{}} {:>7}  {:>9}  {}\n'.format(name, col1, count, '€{:.2f}'.format(total), err)
    table += sep + '\n'
    err_tot = '⚠️ {}'.format(grand_failed) if grand_failed > 0 else '  -'
    table += '{:<{}} {:>7}  {:>9}  {}'.format('TOTALE', col1, grand_count, '€{:.2f}'.format(round(grand_total, 2)), err_tot)

    lines = [
        '📊 {}  ({})'.format(label.upper(), date_str),
        '```',
        table,
        '```',
    ]
    return '\n'.join(lines)


def format_wow(wow):
    """Format week-over-week comparison report."""
    names = getMachineNames()
    today = datetime.date.today()
    this_from = (today - datetime.timedelta(days=6)).strftime('%d/%m')
    last_from = (today - datetime.timedelta(days=13)).strftime('%d/%m')
    last_to   = (today - datetime.timedelta(days=7)).strftime('%d/%m')

    grand_this, grand_last = 0.0, 0.0
    rows = []
    for sn, (this_week, last_week) in wow.items():
        name = names.get(sn, sn)
        if last_week > 0:
            pct = (this_week - last_week) / last_week * 100
            trend = '{:+.1f}%'.format(pct)
        else:
            trend = 'n/d'
        rows.append((name, this_week, last_week, trend))
        grand_this += this_week
        grand_last += last_week

    if grand_last > 0:
        pct = (grand_this - grand_last) / grand_last * 100
        total_trend = '{:+.1f}%'.format(pct)
    else:
        total_trend = 'n/d'

    col1 = max(len(r[0]) for r in rows) + 1
    col1 = max(col1, len('Macchina'))
    sep = '─' * (col1 + 26)

    table  = '{:<{}} {:>8}  {:>8}  {:>7}\n'.format('Macchina', col1, 'Questa', 'Prec.', 'Var.')
    table += sep + '\n'
    for name, this_w, last_w, trend in rows:
        table += '{:<{}} {:>8}  {:>8}  {:>7}\n'.format(
            name, col1, '€{:.2f}'.format(this_w), '€{:.2f}'.format(last_w), trend)
    table += sep + '\n'
    table += '{:<{}} {:>8}  {:>8}  {:>7}'.format(
        'TOTALE', col1, '€{:.2f}'.format(grand_this), '€{:.2f}'.format(grand_last), total_trend)

    lines = [
        '🔁 SETTIMANA SU SETTIMANA',
        'Questa: {} – {}   Prec: {} – {}'.format(
            this_from, today.strftime('%d/%m'), last_from, last_to),
        '```',
        table,
        '```',
    ]
    return '\n'.join(lines)


def format_week_performance(date_from, date_to, this_week, prev_week):
    """'vs previous week' block: revenue, transactions and average ticket."""
    def ticket(week):
        revenue, count = week
        return revenue / count if count else 0.0

    def change(now, before):
        if not before:
            return 'n/d'
        return '{:+.2f}%'.format((now - before) / before * 100).replace('.', ',')

    rows = [
        ('Venduto',         euro(this_week[0]),     change(this_week[0], prev_week[0])),
        ('Transazioni',     str(this_week[1]),       change(this_week[1], prev_week[1])),
        ('Scontrino medio', euro(ticket(this_week)), change(ticket(this_week), ticket(prev_week))),
    ]
    col1 = max(len(r[0]) for r in rows)
    col2 = max(len(r[1]) for r in rows)
    sep = '─' * (col1 + col2 + 12)

    table = '\n'.join('{:<{}}  {:>{}}  {:>8}'.format(label, col1, value, col2, var)
                      for label, value, var in rows)

    prev_from = date_from - datetime.timedelta(days=7)
    prev_to = date_to - datetime.timedelta(days=7)
    lines = [
        '⚖️ VS SETTIMANA PRECEDENTE',
        'Questa: {} – {}   Prec: {} – {}'.format(
            date_from.strftime('%d/%m'), date_to.strftime('%d/%m'),
            prev_from.strftime('%d/%m'), prev_to.strftime('%d/%m')),
        '```',
        '{:<{}}  {:>{}}  {:>8}'.format('', col1, 'Valore', col2, 'Var.'),
        sep,
        table,
        '```',
    ]
    return '\n'.join(lines)


def format_vat(vat, period):
    """Format the VAT-rate sales breakdown into a Telegram message."""
    label = {
        'thismonth': 'Questo mese',
        'lastmonth': 'Mese scorso',
        'last30'   : 'Ultimi 30 giorni',
    }.get(period, period)
    date_from, date_to = date_range(period)
    date_str = '{} – {}'.format(date_from.strftime('%d/%m'), date_to.strftime('%d/%m/%Y'))

    def line(name, taxable, tax, total):
        return '{:<9}{:>9}{:>9}{:>9}'.format(name, taxable, tax, total)

    sep = '─' * 36
    table = [line('Aliquota', 'Imponib.', 'IVA', 'Totale'), sep]
    for r in vat['rows']:
        table.append(line('IVA {}%'.format(r['rate']), '{:.2f}'.format(r['taxable']),
                          '{:.2f}'.format(r['vat']), '{:.2f}'.format(r['total'])))
    if vat['no_rate']:
        table.append(line('No aliq.', '-', '-', '{:.2f}'.format(vat['no_rate'])))
    table.append(sep)
    table.append(line('TOTALE', '{:.2f}'.format(sum(r['taxable'] for r in vat['rows'])),
                      '{:.2f}'.format(sum(r['vat'] for r in vat['rows'])),
                      '{:.2f}'.format(vat['total'])))
    table = '\n'.join(table)

    lines = [
        '🧾 INCASSO PER ALIQUOTA IVA  ({})'.format(date_str),
        '{} · {} vendite · importi in €'.format(label, vat['count']),
        '```',
        table,
        '```',
    ]
    return '\n'.join(lines)


def format_top_slots(per_slot, top=10):
    """One Telegram message per machine: top selling slots (no product name)."""
    names = getMachineNames()
    blocks = []
    for sn, rows in per_slot.items():
        if not rows:
            continue
        lines = [
            '🏷️ {} — Top {} spirali (7gg)'.format(names.get(sn, sn), top),
            '```',
            'Spira  Cod   Qta   Incasso',
            '─' * 26,
        ]
        for r in rows[:top]:
            lines.append('{:>4}  {:>5}  {:>3}x  €{:>6.2f}'.format(
                r['slot'], r['code'], r['qty'], r['revenue']))
        lines.append('```')
        blocks.append('\n'.join(lines))
    return blocks


def format_hourly(per_hour):
    """Telegram message with a bar chart of sales per hour of day."""
    if not per_hour:
        return None
    peak = per_hour.most_common(1)[0][0]
    mx = max(per_hour.values())
    lines = ['🕐 Vendite per fascia oraria — 7gg (picco {:02d}:00)'.format(peak), '```']
    for h in range(24):
        n = per_hour.get(h, 0)
        bar = '█' * round(n / mx * 20) if mx else ''
        lines.append('{:02d}  {:<20} {}'.format(h, bar, n or ''))
    lines.append('```')
    return '\n'.join(lines)


NOTIF_LABELS = {
    'fault':     'Guasti',
    'soldOut':   'Sold-Out',
    'credit':    'Credito',
    'take5':     'Take5',
    'news':      'News',
    'ecommerce': 'E-commerce',
    'ocs':       'OCS',
    'pagopa':    'PagoPA',
    'giftCard':  'Gift Card',
}


def format_alarms(status, notifications, failed_slots=None):
    """Minimal status: '🟢 Tutto OK', or one red line per problem.

    `status` is get_realtime()'s result, or None when it was unavailable.
    `failed_slots` is get_failed_slots()'s result for today.
    """
    problems = []

    if status is not None:
        for card_id, label in (('OFFLINE', 'offline'), ('ALERT', 'in allarme')):
            digits = ''.join(ch for ch in str(status.get(card_id) or '') if ch.isdigit())
            if digits and int(digits):
                problems.append('{} {}'.format(int(digits), label))

    names = getMachineNames()
    for sn, slots in (failed_slots or {}).items():
        per_slot = collections.Counter(slots).most_common()
        problems.append('{}: {} oggi ({} {})'.format(
            names.get(sn, sn),
            '1 vendita non riuscita' if len(slots) == 1 else '{} vendite non riuscite'.format(len(slots)),
            'spirale' if len(per_slot) == 1 else 'spirali',
            ', '.join(slot if n == 1 else '{} ×{}'.format(slot, n) for slot, n in per_slot)))

    for key, cat in notifications.items():
        badge = cat.get('badge', 0)
        if not badge:
            continue
        label = NOTIF_LABELS.get(key, key)
        items = cat.get('notifications') or []
        if not items:
            problems.append('{} ({})'.format(label, badge))
        for n in items:
            vm_sn = n.get('vmSerialNumber', '')
            parts = [names.get(vm_sn, vm_sn)]
            parts.append(n.get('message') or n.get('description') or n.get('text') or '')
            ts = n.get('time') or n.get('timestamp')
            if ts:
                try:
                    parts.append(datetime.datetime.fromtimestamp(ts / 1000, LOCAL_TZ).strftime('%d/%m %H:%M'))
                except Exception:
                    pass
            problems.append('{}: {}'.format(label, ', '.join(p for p in parts if p)))

    if problems:
        return '\n'.join('🔴 ' + p for p in problems)
    if status is None:
        return '🟢 Nessun allarme (stato distributori n/d)'
    return '🟢 Tutto OK'


def build_alarms_message(api):
    """Fleet status + today's failed sales + portal notifications as one minimal message.

    The realtime endpoint is new (portal 5.12) and undocumented: if it fails,
    the message relies on the notifications alone and says so.
    """
    try:
        status = api.get_realtime()
    except Exception as e:
        print('Realtime status unavailable:', e)
        status = None
    return format_alarms(status, api.get_notifications(), api.get_failed_slots('today'))


def end_of_month(dt):
    return (dt + datetime.timedelta(days=1)).month != dt.month


async def cmd_allarmi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, passwd, _ = getMatiPayCredentials()
    _, channel_id = getBotConfig()
    await update.message.reply_text("Attendi, controllo allarmi...")

    api = MatiPayAPI(user, passwd)
    msg = build_alarms_message(api)
    await update.message.reply_text(msg)
    await context.bot.send_message(chat_id=channel_id, text=msg)


async def cmdhandler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msginput = update.message.text.replace('/', '')
    period = telegramcmd[msginput]

    user, passwd, _ = getMatiPayCredentials()
    _, channel_id = getBotConfig()
    await update.message.reply_text("Attendi, sto raccogliendo i dati...")

    api = MatiPayAPI(user, passwd)
    results = api.get_all_machines_total(period)
    msg = format_report(results, period)
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
    await context.bot.send_message(chat_id=channel_id, text=msg,
                                   parse_mode=ParseMode.MARKDOWN)


async def callback_once(context: ContextTypes.DEFAULT_TYPE):
    _, channel_id = getBotConfig()
    user, passwd, _ = getMatiPayCredentials()
    api = MatiPayAPI(user, passwd)

    query_list = ['oggi']
    now = datetime.datetime.now()
    if now.weekday() == 6:           # Sunday
        query_list.append('ultimi7gg')
    if end_of_month(now.date()):     # Last day of month
        query_list.append('questomese')

    for key in query_list:
        period = telegramcmd[key]
        results = api.get_all_machines_total(period)
        msg = format_report(results, period)
        await context.bot.send_message(chat_id=channel_id, text=msg,
                                       parse_mode=ParseMode.MARKDOWN)

        if key == 'ultimi7gg':
            perf = format_week_performance(*api.get_week_performance())
            await context.bot.send_message(chat_id=channel_id, text=perf,
                                           parse_mode=ParseMode.MARKDOWN)

    # Send fleet status + notifications/alarms
    notif_msg = build_alarms_message(api)
    await context.bot.send_message(chat_id=channel_id, text=notif_msg)


class MatiPayBot:
    def __init__(self, tokenid):
        self.app = ApplicationBuilder().token(tokenid).build()
        self.app.add_handler(CommandHandler("oggi",        cmdhandler))
        self.app.add_handler(CommandHandler("ieri",        cmdhandler))
        self.app.add_handler(CommandHandler("ultimi7gg",   cmdhandler))
        self.app.add_handler(CommandHandler("ultimi30gg",  cmdhandler))
        self.app.add_handler(CommandHandler("questomese",  cmdhandler))
        self.app.add_handler(CommandHandler("mescorso",    cmdhandler))
        self.app.add_handler(CommandHandler("allarmi",     cmd_allarmi))

        self.app.job_queue.run_once(callback_once, when=5)
        self.app.run_polling()



def test():
    user, passwd, _ = getMatiPayCredentials()
    api = MatiPayAPI(user, passwd)

    for period in ('today', 'yesterday', 'last7', 'thismonth', 'lastmonth'):
        results = api.get_all_machines_total(period)
        print(format_report(results, period))
        print()


async def send_report():
    token_id, channel_id = getBotConfig()
    user, passwd, _ = getMatiPayCredentials()
    api = MatiPayAPI(user, passwd)

    now = datetime.datetime.now()
    is_end_of_month = end_of_month(now.date())

    from telegram import Bot
    bot = Bot(token=token_id)

    # Sunday: KPIs vs the previous week
    if now.weekday() == 6:
        perf = format_week_performance(*api.get_week_performance())
        print(perf)
        await bot.send_message(chat_id=channel_id, text=perf,
                               parse_mode=ParseMode.MARKDOWN)

    # Last 7 days: top selling slots + hourly distribution
    per_slot, per_hour = api.get_slot_and_hourly('last7')
    for block in format_top_slots(per_slot, top=10):
        print(block)
        await bot.send_message(chat_id=channel_id, text=block,
                               parse_mode=ParseMode.MARKDOWN)
    hourly = format_hourly(per_hour)
    if hourly:
        print(hourly)
        await bot.send_message(chat_id=channel_id, text=hourly,
                               parse_mode=ParseMode.MARKDOWN)

    # Sales tables only on last day of month: today and the last 7 days are in the graph below
    messages = []
    if is_end_of_month:
        for key in ('ultimi30gg', 'questomese'):
            period = telegramcmd[key]
            msg = format_report(api.get_all_machines_total(period), period)
            print(msg)
            messages.append(msg)
            await bot.send_message(chat_id=channel_id, text=msg,
                                   parse_mode=ParseMode.MARKDOWN)

    # Week over week — only on last day of month
    if is_end_of_month:
        wow = api.get_week_over_week()
        msg = format_wow(wow)
        print(msg)
        await bot.send_message(chat_id=channel_id, text=msg,
                               parse_mode=ParseMode.MARKDOWN)

        # VAT-rate breakdown for the month
        vat = api.get_vat_breakdown('thismonth')
        vat_msg = format_vat(vat, 'thismonth')
        print(vat_msg)
        await bot.send_message(chat_id=channel_id, text=vat_msg,
                               parse_mode=ParseMode.MARKDOWN)

    # 7-day graph
    breakdown = api.get_daily_breakdown(days=7)
    graph_7d = build_graph(breakdown)
    try:
        with open(graph_7d, 'rb') as f:
            await bot.send_photo(chat_id=channel_id, photo=f,
                                 caption='📈 Incasso — Ultimi 7 giorni')
    finally:
        os.remove(graph_7d)

    # Monthly trend graph — only on last day of month
    if is_end_of_month:
        trend = api.get_monthly_trend()
        graph_trend = build_monthly_trend_graph(trend)
        try:
            with open(graph_trend, 'rb') as f:
                await bot.send_photo(chat_id=channel_id, photo=f,
                                     caption='📊 Andamento mensile')
            # send_email(graph_trend, '\n\n'.join(messages))
        finally:
            os.remove(graph_trend)

    # Fleet status + notifications / alarms
    notif_msg = build_alarms_message(api)
    print(notif_msg)
    await bot.send_message(chat_id=channel_id, text=notif_msg)


def format_failure(error):
    """One-line alert for a report that could not be completed."""
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    if status in (401, 403) or 'Login failed' in str(error):
        # An expired password still "logs in", then every API call answers 403
        return '🔴 Report interrotto: accesso al portale negato. Password scaduta?'
    if isinstance(error, requests.exceptions.ConnectionError):
        return '🔴 Report interrotto: portale non raggiungibile'
    return '🔴 Report interrotto: {}: {}'.format(type(error).__name__, str(error)[:150])


async def send_failure_alert(error):
    """Tell the channel the report failed; never raise, the cron log has the details."""
    try:
        from telegram import Bot
        token_id, channel_id = getBotConfig()
        await Bot(token=token_id).send_message(chat_id=channel_id, text=format_failure(error))
    except Exception as e:
        print('Failure alert not sent:', e)


async def main():
    try:
        await send_report()
    except Exception as e:
        await send_failure_alert(e)
        raise


if __name__ == '__main__':
    import asyncio
    asyncio.run(main())
