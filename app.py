"""
Gut Microbiota Binder Design Database
启动: python app.py  →  浏览器打开 http://127.0.0.1:5000

数据模型: Species -> Target_Protein -> Binder
  * 一个菌种可以有多个靶蛋白 (Protein_ID = <Species_ID>-T00N)
  * Binder 通过 Protein_ID 挂到具体靶蛋白上
  * Qualified = 1 表示 dG_separated < 0（通过结合能筛选）
"""
import hmac
import random
import sqlite3
import os
import re

from flask import Flask, Response, render_template, g, request

app = Flask(__name__)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "binder_db.db")
MD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "md_plots")
PDB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "pdb_files")
TPDB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "target_pdb_files")

# Public GitHub repository URL
REPO_URL = "https://github.com/rumbling1314/Gut-Microbiota-Targeted-Peptide-Binder-Database"


# Database version (semantic versioning, read from the VERSION file)
def _read_version():
    vp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    try:
        return open(vp, encoding='utf-8').read().strip()
    except Exception:
        return "0.0.0"


DB_VERSION = _read_version()


@app.context_processor
def inject_meta():
    return {'DB_VERSION': DB_VERSION, 'REPO_URL': REPO_URL}


@app.template_filter('seq_html')
def seq_html(seq, start=None, end=None):
    """Monospace sequence in groups of ten, optionally highlighting [start, end] (1-based)."""
    from markupsafe import Markup, escape
    s = (seq or '').upper()
    out, n = [], len(s)
    for i in range(0, n, 10):
        chunk = escape(s[i:i + 10])
        a, b = i + 1, min(i + 10, n)
        if start and end and not (b < start or a > end):
            out.append('<span class="hl">%s</span>' % chunk)
        else:
            out.append(str(chunk))
        out.append(' ')
    return Markup(''.join(out))


# ---------------------------------------------------------------------------
# Optional HTTP Basic Auth.
# The site stays open when SITE_PASSWORD is unset (local development), and is
# closed to everyone but the given credentials when it is set (deployment).
#   SITE_USER      username, default "peptidewell"
#   SITE_PASSWORD  password; setting this variable is what turns auth on
# Every route is protected, including /static, so figures and PDB files cannot
# be pulled directly either.
# ---------------------------------------------------------------------------
SITE_USER = os.environ.get('SITE_USER', 'peptidewell')
SITE_PASSWORD = os.environ.get('SITE_PASSWORD', '')


@app.before_request
def _require_auth():
    if not SITE_PASSWORD:
        return None
    auth = request.authorization
    if (auth is not None
            and hmac.compare_digest(auth.username or '', SITE_USER)
            and hmac.compare_digest(auth.password or '', SITE_PASSWORD)):
        return None
    return Response(
        'Authentication required.\n', 401,
        {'WWW-Authenticate': 'Basic realm="Gut Microbiota Peptide Database", charset="UTF-8"'})


# MD 8 types of analysis plots (filename prefix, title, description)
PLOT_META = [
    ('rmsd',        'RMSD (Root-Mean-Square Deviation)', 'Overall structural stability of the complex over simulation time'),
    ('rmsf',        'RMSF (Root-Mean-Square Fluctuation)', 'Flexibility and local fluctuations of individual residues'),
    ('rg',          'Rg (Radius of Gyration)',           'Change in the overall compactness of the molecule over time'),
    ('hbond',       'Number of Hydrogen Bonds',          'Hydrogen bonds between the binder and target over time'),
    ('mindist',     'Minimum Distance',                  'Closest distance between the binder and target protein'),
    ('temperature', 'Temperature',                       'Temperature coupling stability (target ~310 K)'),
    ('pressure',    'Pressure',                          'Pressure coupling stability'),
    ('potential',   'Potential Energy',                  'Potential energy of the system over simulation time'),
]


def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db:
        db.close()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _design_num(structure_file):
    """'007_128_dldesign_0_cycle1_af2pred.pdb' -> '128' (the MD folder name).

    Only the original design (dldesign_0_cycle1) was submitted to MD; the optimised
    re-designs (dldesign_<k>, k != 0) have no trajectories yet, so they must not be
    mapped onto the original's folder.
    """
    m = re.search(r'\d+_(\d+)_dldesign_0_cycle1', structure_file or '')
    return m.group(1) if m else None


def _md_index():
    """{(Species_ID, design_number)} for every MD folder on disk."""
    out = set()
    if os.path.isdir(MD_DIR):
        for sid in os.listdir(MD_DIR):
            sd = os.path.join(MD_DIR, sid)
            if os.path.isdir(sd):
                for d in os.listdir(sd):
                    if os.path.isdir(os.path.join(sd, d)):
                        out.add((sid, d))
    return out


HAS_MD = None


def _md_lookup():
    global HAS_MD
    if HAS_MD is None:
        HAS_MD = _md_index()
    return HAS_MD


def protein_type(t):
    """Derived protein class from the SignalP + DeepTMHMM predictions."""
    sig = t['SignalP_Category'] or ''
    tm = t['DeepTMHMM_Type'] or ''
    if sig.startswith('SPII'):
        return 'Lipoprotein'
    if tm == 'beta':
        return 'Beta-barrel'
    if tm in ('TM', 'SP+TM'):
        return 'Transmembrane'
    if sig.startswith('SPI') or tm == 'SP':
        return 'Secreted'
    return 'Other'


def has_md_for(row):
    """Return True if GROMACS MD plots exist on disk for a binder row."""
    num = _design_num(row['Structure_File'])
    return bool(num and (row['Species_ID'], num) in _md_lookup())


def parse_specificity(raw):
    """Parse Target_Protein.Specificity into structured display fields without altering content."""
    if not raw:
        return None
    parts = [p.strip() for p in raw.split('；') if p.strip()]
    tier_raw = parts[0] if parts else ''
    if tier_raw.startswith('种特异'):
        tier, tier_en, tier_cls = tier_raw, 'Species-specific', 'badge-green'
    elif tier_raw.startswith('属特异'):
        tier, tier_en, tier_cls = tier_raw, 'Genus-specific', 'badge-blue'
    elif tier_raw.startswith('科级'):
        tier, tier_en, tier_cls = tier_raw, 'Broad (Family+)', 'badge-orange'
    else:
        tier, tier_en, tier_cls = tier_raw, tier_raw, 'badge-grey'

    res_info = ''
    scope = ''
    cross = []
    for p in parts[1:]:
        if p.startswith('种特异残基'):
            res_info = p
        elif p.startswith('适用范围'):
            scope = p.split(':', 1)[-1].strip()
        elif p.startswith('最近交叉'):
            cross.append(p.split(':', 1)[-1].strip())
        else:
            cross.append(p)
    return {
        'raw': raw,
        'tier': tier,
        'tier_en': tier_en,
        'tier_cls': tier_cls,
        'res_info': res_info,
        'scope': scope,
        'cross': cross,
    }


def _pdb_first_residue(path):
    """First residue number of a PDB (design structures keep the original numbering)."""
    try:
        for line in open(path, errors='replace'):
            if line.startswith('ATOM'):
                return int(line[22:26]), (line[21].strip() or 'A')
    except (OSError, ValueError):
        pass
    return 1, 'A'


def _bubble_item(r, amax, dg_abs_max, md_ids):
    """Build display dictionary for one binder bubble."""
    scored = r['Raw_Score'] is not None
    dg_val = r['Raw_Score']
    if not scored:
        cls, e_cls = 'ns', 'ns'
    elif not r['Qualified']:
        cls, e_cls = 'no', 'no'
    else:
        cls = 'ok'
        if dg_val <= -30:
            e_cls = 'ok-strong'
        elif dg_val <= -10:
            e_cls = 'ok-mid'
        else:
            e_cls = 'ok-weak'

    dsasa = r['dSASA_int'] or 0
    size_dsasa = int(round(46 + 18 * (dsasa / amax) ** 0.5))
    dg_mag = abs(dg_val) if (scored and dg_val < 0) else 0
    size_dg = int(round(46 + 18 * (dg_mag / dg_abs_max) ** 0.5)) if dg_abs_max else 52
    plddt = r['pLDDT_binder']
    size_plddt = int(round(44 + 20 * max(0.0, min(1.0, ((plddt or 70) - 65) / 32.0))))
    has_md = bool(md_ids and r['Binder_ID'] in md_ids)

    spec_info = parse_specificity(r['Specificity']) if 'Specificity' in r.keys() else None
    ptype = protein_type(r) if 'SignalP_Category' in r.keys() else 'Other'

    return {
        'id': r['Binder_ID'],
        'tail': r['Binder_ID'].split('-')[-1],
        'pid': r['Protein_ID'] or '',
        'sid': r['Species_ID'],
        'sp': r['Scientific_Name'],
        'cn': r['Chinese_Name'] or '',
        'dg': ('%.1f' % dg_val) if scored else 'n/a',
        'dg_full': ('%.2f' % dg_val) if scored else 'n/a',
        'dg_num': round(dg_val, 3) if scored else None,
        'cls': cls,
        'e_cls': e_cls,
        'size': size_dsasa,
        'size_dg': size_dg,
        'size_plddt': size_plddt,
        'dsasa': int(round(dsasa)) if r['dSASA_int'] is not None else None,
        'pae': round(r['PAE_interaction'], 2) if r['PAE_interaction'] is not None else None,
        'plddt': round(plddt, 1) if plddt is not None else None,
        'hbonds': r['hbonds_int'],
        'length': r['Length'],
        'qual': bool(r['Qualified']),
        'md': has_md,
        'sdf': r['Structure_File'],
        'tag': (r['Protein_ID'] or '').split('-')[-1],
        'spec_en': spec_info['tier_en'] if spec_info else 'Unannotated',
        'ptype': ptype,
    }


def _energy_tier(r):
    if r['Raw_Score'] is None:
        return ('5_unscored', 'Unscored', 'No Rosetta score in source data')
    if not r['Qualified']:
        return ('4_failed', 'Failed Screen (dG ≥ 0)', 'Rosetta dG_separated ≥ 0 REU')
    if r['Raw_Score'] <= -30:
        return ('1_strong', 'Strong Affinity (dG ≤ -30)', 'Top binding energy tier (REU ≤ -30)')
    if r['Raw_Score'] <= -10:
        return ('2_moderate', 'Moderate Affinity (-30 < dG ≤ -10)', 'Mid binding energy tier')
    return ('3_weak', 'Weak Affinity (-10 < dG < 0)', 'Passed screen with modest dG')


def _length_bucket(r):
    ln = r['Length']
    if ln is None:
        return ('4_unknown', 'Unknown Length', 'No length recorded')
    if ln <= 54:
        return ('1_50_54', '50–54 aa', 'Compact peptide scaffolds')
    if ln <= 59:
        return ('2_55_59', '55–59 aa', 'Medium-length scaffolds')
    return ('3_60_65', '60–65 aa', 'Extended peptide scaffolds')


def _bubble_groups(rows, group_by='species', sort_by='default', md_ids=None):
    """Group binders into panels by strain, target, energy tier, specificity, protein type, MD, or length."""
    groups = {}
    meta_map = {}
    areas = [r['dSASA_int'] or 0 for r in rows]
    amax = max(areas) if areas and max(areas) > 0 else 1
    neg_dgs = [abs(r['Raw_Score']) for r in rows if r['Raw_Score'] is not None and r['Raw_Score'] < 0]
    dg_abs_max = max(neg_dgs) if neg_dgs else 1

    tier_order = {
        'Species-specific': '1_sp', 'Genus-specific': '2_gen',
        'Broad (Family+)': '3_broad', 'Unannotated': '4_na',
        'Secreted': '1_sec', 'Lipoprotein': '2_lipo', 'Beta-barrel': '3_beta',
        'Transmembrane': '4_tm', 'Other': '5_other',
    }

    for r in rows:
        if group_by == 'species':
            k = r['Species_ID']
            meta_map[k] = (k, r['Scientific_Name'], r['Chinese_Name'] or '', '/species/%s' % k)
        elif group_by == 'target':
            k = r['Protein_ID'] or 'Unassigned'
            acc = r['ID_Accession'] if 'ID_Accession' in r.keys() else ''
            sub = r['Scientific_Name'] + (' · ' + acc if acc else '')
            meta_map[k] = (k, k, sub, '/proteins/%s' % k if r['Protein_ID'] else '#')
        elif group_by == 'energy':
            ord_k, title, sub = _energy_tier(r)
            k = ord_k
            meta_map[k] = (ord_k, title, sub, None)
        elif group_by == 'spec':
            sp_i = parse_specificity(r['Specificity']) if 'Specificity' in r.keys() else None
            label = sp_i['tier_en'] if sp_i else 'Unannotated'
            ord_k = tier_order.get(label, '9_' + label)
            k = ord_k
            sub_desc = {
                'Species-specific': '单菌精准靶向 · Single-species precision targets',
                'Genus-specific': '同属广谱 · Genus-level conserved targets',
                'Broad (Family+)': '跨属广谱 · Family+ conserved targets',
                'Unannotated': 'Specificity not yet annotated',
            }.get(label, '')
            meta_map[k] = (ord_k, label, sub_desc, None)
        elif group_by == 'ptype':
            pt = protein_type(r) if 'SignalP_Category' in r.keys() else 'Other'
            ord_k = tier_order.get(pt, '9_' + pt)
            k = ord_k
            meta_map[k] = (ord_k, pt, 'Target protein structural/secretion class', None)
        elif group_by == 'md':
            has = bool(md_ids and r['Binder_ID'] in md_ids)
            k = '1_md' if has else '2_no_md'
            title = 'MD Validated (8 GROMACS plots)' if has else 'Pending MD Validation'
            sub = 'Trajectory plots available' if has else 'No MD plots generated yet'
            meta_map[k] = (k, title, sub, '/md' if has else None)
        elif group_by == 'length':
            ord_k, title, sub = _length_bucket(r)
            k = ord_k
            meta_map[k] = (ord_k, title, sub, None)
        else:
            k = r['Species_ID']
            meta_map[k] = (k, r['Scientific_Name'], r['Chinese_Name'] or '', '/species/%s' % k)

        groups.setdefault(k, []).append(r)

    out = []
    for k, items in groups.items():
        items = sorted(items, key=lambda r: (not r['Qualified'],
                                             r['Raw_Score'] if r['Raw_Score'] is not None else 999))
        bubbles = [_bubble_item(r, amax, dg_abs_max, md_ids) for r in items]

        # Sub-group multi-target strains by Protein_ID for clarity
        multi = len({r['Protein_ID'] for r in items if r['Protein_ID']}) > 1
        subgroups = None
        if group_by == 'species' and multi:
            by_pid = {}
            for b in bubbles:
                by_pid.setdefault(b['pid'] or 'Other', []).append(b)
            subgroups = []
            for pid in sorted(by_pid.keys()):
                sitems = by_pid[pid]
                subgroups.append({
                    'pid': pid,
                    'href': '/proteins/%s' % pid if pid != 'Other' else None,
                    'spec_en': sitems[0]['spec_en'],
                    'n': len(sitems),
                    'n_ok': sum(1 for x in sitems if x['qual']),
                    'binders': sitems,
                })

        ord_k, name, sub_prefix, href = meta_map[k]
        sub = ('%s · %d binder%s' % (sub_prefix, len(items), '' if len(items) == 1 else 's')) if sub_prefix else (
            '%d binder%s' % (len(items), '' if len(items) == 1 else 's'))
        n_ok = sum(1 for r in items if r['Qualified'])
        n_md = sum(1 for b in bubbles if b['md'])
        scored_vals = [r['Raw_Score'] for r in items if r['Raw_Score'] is not None]
        best_dg = min(scored_vals) if scored_vals else None
        pass_rate = round(100.0 * n_ok / len(items), 1) if items else 0.0

        out.append({
            'key': k, 'ord': ord_k, 'name': name, 'sub': sub, 'href': href,
            'multi': multi, 'subgroups': subgroups,
            'n': len(items), 'n_ok': n_ok, 'n_md': n_md,
            'best_dg': round(best_dg, 1) if best_dg is not None else None,
            'pass_rate': pass_rate,
            'binders': bubbles,
        })

    if sort_by == 'best_dg':
        out.sort(key=lambda g: (g['best_dg'] is None, g['best_dg'] if g['best_dg'] is not None else 999, g['ord']))
    elif sort_by == 'pass_rate':
        out.sort(key=lambda g: (-g['pass_rate'], -g['n_ok'], g['best_dg'] if g['best_dg'] is not None else 999))
    elif sort_by == 'count':
        out.sort(key=lambda g: (-g['n'], g['best_dg'] if g['best_dg'] is not None else 999, g['ord']))
    elif sort_by == 'name':
        out.sort(key=lambda g: (g['name'].lower(), g['ord']))
    else:
        if group_by in ('energy', 'spec', 'ptype', 'md', 'length'):
            out.sort(key=lambda g: g['ord'])
        else:
            out.sort(key=lambda g: (-g['n'], g['best_dg'] if g['best_dg'] is not None else 999, g['ord']))
    return out


# ---------------------------------------------------------------------------
# 首页
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    db = get_db()
    s = {}
    s['species'] = db.execute("SELECT COUNT(*) FROM Species").fetchone()[0]
    s['proteins'] = db.execute("SELECT COUNT(*) FROM Target_Protein").fetchone()[0]
    s['binders'] = db.execute("SELECT COUNT(*) FROM Binder").fetchone()[0]
    s['qualified'] = db.execute("SELECT COUNT(*) FROM Binder WHERE Qualified=1").fetchone()[0]
    s['success_species'] = db.execute("SELECT COUNT(DISTINCT Species_ID) FROM Binder").fetchone()[0]
    s['success_proteins'] = db.execute(
        "SELECT COUNT(DISTINCT Protein_ID) FROM Binder").fetchone()[0]
    s['md_binders'] = len(_md_lookup())
    s['pass_rate'] = round(100.0 * s['qualified'] / s['binders'], 1) if s['binders'] else 0.0

    recent = db.execute("""
        SELECT b.*, sp.Scientific_Name, sp.Chinese_Name
        FROM Binder b JOIN Species sp ON b.Species_ID = sp.Species_ID
        WHERE b.Qualified = 1 AND b.Raw_Score IS NOT NULL
        ORDER BY b.Raw_Score ASC LIMIT 10
    """).fetchall()
    md_ids = {r['Binder_ID'] for r in recent if has_md_for(r)}

    pending = db.execute("""
        SELECT Species_ID, Chinese_Name, Scientific_Name FROM Species
        WHERE Species_ID NOT IN (SELECT DISTINCT Species_ID FROM Binder)
        ORDER BY Species_ID
    """).fetchall()
    s['species_pending'] = len(pending)

    # Scatter plot data across all scored binders (read-only)
    all_binders = db.execute("""
        SELECT b.Binder_ID, b.Species_ID, b.Protein_ID, b.Raw_Score, b.PAE_interaction,
               b.pLDDT_binder, b.dSASA_int, b.Qualified, b.Structure_File, sp.Scientific_Name
        FROM Binder b JOIN Species sp ON b.Species_ID = sp.Species_ID
        WHERE b.Raw_Score IS NOT NULL AND b.PAE_interaction IS NOT NULL
    """).fetchall()
    scatter_data = [{
        'id': r['Binder_ID'],
        'sid': r['Species_ID'],
        'sp': r['Scientific_Name'],
        'pid': r['Protein_ID'],
        'dg': round(r['Raw_Score'], 3),
        'pae': round(r['PAE_interaction'], 3),
        'plddt': round(r['pLDDT_binder'], 1) if r['pLDDT_binder'] is not None else None,
        'dsasa': round(r['dSASA_int'], 0) if r['dSASA_int'] is not None else 0,
        'qual': bool(r['Qualified']),
        'md': has_md_for(r),
    } for r in all_binders]

    # Protein type & specificity distribution
    t_rows = db.execute("SELECT SignalP_Category, DeepTMHMM_Type, Specificity FROM Target_Protein").fetchall()
    type_order = ['Secreted', 'Lipoprotein', 'Beta-barrel', 'Transmembrane', 'Other']
    type_counts = {k: 0 for k in type_order}
    spec_counts = {'Species-specific': 0, 'Genus-specific': 0, 'Broad (Family+)': 0, 'Unannotated': 0}
    for tr in t_rows:
        pt = protein_type(tr)
        type_counts[pt] = type_counts.get(pt, 0) + 1
        sp_info = parse_specificity(tr['Specificity'])
        if not sp_info:
            spec_counts['Unannotated'] += 1
        else:
            spec_counts[sp_info['tier_en']] = spec_counts.get(sp_info['tier_en'], 0) + 1

    # 3D carousel: a few binder complexes, re-shuffled on every page load
    pool = [r for r in db.execute("""
        SELECT b.Binder_ID, b.Species_ID, b.Structure_File, b.Raw_Score, b.PAE_interaction,
               b.pLDDT_binder, b.dSASA_int, b.Qualified, sp.Scientific_Name
        FROM Binder b JOIN Species sp ON b.Species_ID = sp.Species_ID
        WHERE b.Qualified = 1 AND b.Structure_File IS NOT NULL
    """) if os.path.isfile(os.path.join(PDB_DIR, r['Structure_File'] or ''))]
    random.shuffle(pool)
    carousel = [{'id': r['Binder_ID'], 'species': r['Scientific_Name'], 'sid': r['Species_ID'],
                 'file': r['Structure_File'],
                 'dg': round(r['Raw_Score'], 2) if r['Raw_Score'] is not None else None,
                 'pae': round(r['PAE_interaction'], 2) if r['PAE_interaction'] is not None else None,
                 'plddt': round(r['pLDDT_binder'], 1) if r['pLDDT_binder'] is not None else None,
                 'dsasa': round(r['dSASA_int'], 0) if r['dSASA_int'] is not None else None}
                for r in pool[:8]]

    return render_template('index.html', stats=s, recent=recent, md_ids=md_ids,
                           pending=pending, carousel=carousel, scatter_data=scatter_data,
                           type_counts=type_counts, spec_counts=spec_counts)


# ---------------------------------------------------------------------------
# 菌种
# ---------------------------------------------------------------------------
@app.route('/species')
def species_list():
    db = get_db()
    q = request.args.get('q', '')
    status = request.args.get('status', 'all')
    if q:
        all_rows = db.execute("""
            SELECT s.*,
                   (SELECT COUNT(*) FROM Target_Protein p WHERE p.Species_ID=s.Species_ID) as protein_cnt,
                   (SELECT COUNT(*) FROM Binder b WHERE b.Species_ID=s.Species_ID) as binder_cnt,
                   (SELECT COUNT(*) FROM Binder b WHERE b.Species_ID=s.Species_ID AND b.Qualified=1) as qual_cnt
            FROM Species s WHERE s.Scientific_Name LIKE ? OR s.Chinese_Name LIKE ? OR s.Species_ID LIKE ?
            ORDER BY s.Species_ID
        """, (f'%{q}%', f'%{q}%', f'%{q}%')).fetchall()
    else:
        all_rows = db.execute("""
            SELECT s.*,
                   (SELECT COUNT(*) FROM Target_Protein p WHERE p.Species_ID=s.Species_ID) as protein_cnt,
                   (SELECT COUNT(*) FROM Binder b WHERE b.Species_ID=s.Species_ID) as binder_cnt,
                   (SELECT COUNT(*) FROM Binder b WHERE b.Species_ID=s.Species_ID AND b.Qualified=1) as qual_cnt
            FROM Species s ORDER BY s.Species_ID
        """).fetchall()

    counts = {
        'all': len(all_rows),
        'done': sum(1 for r in all_rows if r['binder_cnt'] > 0),
        'target': sum(1 for r in all_rows if r['binder_cnt'] == 0 and r['protein_cnt'] > 0),
        'pending': sum(1 for r in all_rows if r['protein_cnt'] == 0 and r['binder_cnt'] == 0),
    }
    if status == 'done':
        rows = [r for r in all_rows if r['binder_cnt'] > 0]
    elif status == 'target':
        rows = [r for r in all_rows if r['binder_cnt'] == 0 and r['protein_cnt'] > 0]
    elif status == 'pending':
        rows = [r for r in all_rows if r['protein_cnt'] == 0 and r['binder_cnt'] == 0]
    else:
        rows = all_rows

    view = request.args.get('view', 'card')
    cards = []
    if view == 'card':
        for s in rows:
            tlist = []
            for t in db.execute("SELECT * FROM Target_Protein WHERE Species_ID=? ORDER BY Protein_ID",
                                (s['Species_ID'],)):
                bs = db.execute("""SELECT Binder_ID, Raw_Score, Qualified FROM Binder
                                   WHERE Protein_ID=? ORDER BY Qualified DESC, Raw_Score""",
                                (t['Protein_ID'],)).fetchall()
                tlist.append({'t': t, 'binders': bs,
                              'spec': parse_specificity(t['Specificity']),
                              'n_ok': sum(1 for b in bs if b['Qualified'])})
            cards.append({'s': s, 'targets': tlist})
    return render_template('species.html', species=rows, q=q, view=view, status=status,
                           counts=counts, cards=cards)


@app.route('/species/<sid>')
def species_detail(sid):
    db = get_db()
    sp = db.execute("SELECT * FROM Species WHERE Species_ID=?", (sid,)).fetchone()
    if not sp:
        return "未找到", 404
    raw_proteins = db.execute("SELECT * FROM Target_Protein WHERE Species_ID=? ORDER BY Protein_ID",
                              (sid,)).fetchall()
    proteins = []
    for p in raw_proteins:
        d = dict(p)
        d['ptype'] = protein_type(p)
        d['spec'] = parse_specificity(p['Specificity'])
        proteins.append(d)
    binders = db.execute("SELECT * FROM Binder WHERE Species_ID=? ORDER BY Qualified DESC, Raw_Score",
                         (sid,)).fetchall()
    md_ids = {b['Binder_ID'] for b in binders if has_md_for(b)}
    return render_template('species_detail.html', sp=sp, proteins=proteins, binders=binders, md_ids=md_ids)


# ---------------------------------------------------------------------------
# 靶蛋白
# ---------------------------------------------------------------------------
@app.route('/proteins')
def protein_list():
    db = get_db()
    q = request.args.get('q', '')
    loc_sel = request.args.get('loc', 'all')
    type_sel = request.args.get('type', 'all')
    spec_sel = request.args.get('spec', 'all')
    view = request.args.get('view', 'card')
    rows = db.execute("""
        SELECT p.*, s.Scientific_Name, s.Chinese_Name,
               (SELECT COUNT(*) FROM Binder b WHERE b.Protein_ID=p.Protein_ID) as binder_cnt,
               (SELECT COUNT(*) FROM Binder b WHERE b.Protein_ID=p.Protein_ID AND b.Qualified=1) as qual_cnt
        FROM Target_Protein p JOIN Species s ON p.Species_ID=s.Species_ID
        ORDER BY p.Protein_ID
    """).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d['ptype'] = protein_type(r)
        d['spec'] = parse_specificity(r['Specificity'])
        d['spec_tier'] = d['spec']['tier_en'] if d['spec'] else 'Unannotated'
        items.append(d)

    loc_all = sorted({i['DeepLocPro_Location'] or 'Not predicted' for i in items})
    type_all = ['Secreted', 'Lipoprotein', 'Transmembrane', 'Beta-barrel', 'Other']
    spec_all = ['Species-specific', 'Genus-specific', 'Broad (Family+)', 'Unannotated']
    loc_counts = {k: sum(1 for i in items if (i['DeepLocPro_Location'] or 'Not predicted') == k)
                  for k in loc_all}
    type_counts = {k: sum(1 for i in items if i['ptype'] == k) for k in type_all}
    spec_counts = {k: sum(1 for i in items if i['spec_tier'] == k) for k in spec_all}

    def keep(i):
        if q and not (q.lower() in (i['Protein_ID'] or '').lower()
                      or q.lower() in (i['Scientific_Name'] or '').lower()
                      or q.lower() in (i['ID_Accession'] or '').lower()):
            return False
        if loc_sel != 'all' and (i['DeepLocPro_Location'] or 'Not predicted') != loc_sel:
            return False
        if type_sel != 'all' and i['ptype'] != type_sel:
            return False
        if spec_sel != 'all' and i['spec_tier'] != spec_sel:
            return False
        return True

    shown = [i for i in items if keep(i)]
    if view == 'card':
        for i in shown:
            i['binders'] = db.execute("""SELECT Binder_ID, Raw_Score, Qualified FROM Binder
                                         WHERE Protein_ID=? ORDER BY Qualified DESC, Raw_Score""",
                                      (i['Protein_ID'],)).fetchall()

    return render_template('proteins.html', proteins=shown, q=q, view=view,
                           loc_sel=loc_sel, type_sel=type_sel, spec_sel=spec_sel,
                           loc_all=loc_all, loc_counts=loc_counts,
                           type_all=type_all, type_counts=type_counts,
                           spec_all=spec_all, spec_counts=spec_counts,
                           total=len(items))


@app.route('/proteins/<pid>')
def protein_detail(pid):
    db = get_db()
    p = db.execute("""
        SELECT p.*, s.Scientific_Name, s.Chinese_Name
        FROM Target_Protein p JOIN Species s ON p.Species_ID=s.Species_ID
        WHERE p.Protein_ID=?
    """, (pid,)).fetchone()
    if not p:
        return "未找到", 404
    binders = db.execute("""
        SELECT * FROM Binder WHERE Protein_ID=? ORDER BY Qualified DESC, Raw_Score
    """, (p['Protein_ID'],)).fetchall()
    md_ids = {b['Binder_ID'] for b in binders if has_md_for(b)}

    target_pdb = p['Design_PDB'] or (p['Protein_ID'] + '_target.pdb')
    tp_path = os.path.join(TPDB_DIR, target_pdb)
    if not os.path.isfile(tp_path):
        target_pdb = None
    fasta = {'full': p['Full_Fasta'], 'design': p['Design_Fasta']}

    region = None
    if p['Design_Region'] and '-' in p['Design_Region']:
        a, b = p['Design_Region'].split('-', 1)
        if a.strip().isdigit() and b.strip().isdigit():
            region = (int(a), int(b))

    # hotspots are stored in design-construct coordinates; the design PDB may keep the
    # original residue numbering (AMU 106-330, LGA 23-357), so shift to PDB numbers here
    hot_design = []
    if p['Hotspots_Design']:
        hot_design = [int(x) for x in re.findall(r'\d+', p['Hotspots_Design'])]
    elif p['Notes']:
        hot_design = [int(m[1]) for m in re.findall(r'([AB])(\d+)', p['Notes'])]
    pdb_first, hot_chain = 1, 'A'
    if target_pdb:
        pdb_first, hot_chain = _pdb_first_residue(tp_path)
    hot = [pdb_first + i - 1 for i in hot_design]
    hot_full = [region[0] + i - 1 for i in hot_design] if region else []

    # compartment probabilities, biggest first
    comps = [('Extracellular', p['Loc_Extracellular']), ('Outer Membrane', p['Loc_OuterMem']),
             ('Cytoplasmic Membrane', p['Loc_CytMem']), ('Periplasmic', p['Loc_Periplasmic']),
             ('Cell Wall & Surface', p['Loc_CellWall']), ('Cytoplasmic', p['Loc_Cytoplasmic'])]
    comps = sorted([(n, v) for n, v in comps if v is not None], key=lambda x: -x[1])
    COLORS = {'Extracellular': '#059669', 'Outer Membrane': '#d97706',
              'Cytoplasmic Membrane': '#2563eb', 'Periplasmic': '#7c3aed',
              'Cell Wall & Surface': '#0d9488', 'Cytoplasmic': '#94a3b8'}
    loc_bars = [{'name': n, 'p': round(100.0 * v, 1), 'color': COLORS.get(n, '#94a3b8')}
                for n, v in comps]

    return render_template('protein_detail.html', p=p, binders=binders, md_ids=md_ids,
                           target_pdb=target_pdb, fasta=fasta, hot=hot, hot_chain=hot_chain,
                           region=region, hot_design=hot_design, hot_full=hot_full,
                           loc_bars=loc_bars, ptype=protein_type(p),
                           spec=parse_specificity(p['Specificity']))


# ---------------------------------------------------------------------------
# Binder
# ---------------------------------------------------------------------------
@app.route('/binders')
def binder_list():
    db = get_db()
    q = request.args.get('q', '')
    status = request.args.get('status', 'all')
    view = request.args.get('view', 'table')
    where, args = [], []
    if q:
        where.append("(b.Binder_ID LIKE ? OR b.Binder_Sequence LIKE ? OR sp.Scientific_Name LIKE ?)")
        args += [f'%{q}%', f'%{q}%', f'%{q}%']
    if status == 'pass':
        where.append("b.Qualified = 1")
    elif status == 'fail':
        where.append("b.Qualified = 0")
    sql = """SELECT b.*, sp.Scientific_Name, sp.Chinese_Name,
                    p.SignalP_Category, p.DeepTMHMM_Type, p.Specificity,
                    p.DeepLocPro_Location, p.ID_Accession
             FROM Binder b
             JOIN Species sp ON b.Species_ID=sp.Species_ID
             LEFT JOIN Target_Protein p ON b.Protein_ID=p.Protein_ID"""
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY b.Qualified DESC, b.Raw_Score"
    rows = db.execute(sql, args).fetchall()
    md_ids = {r['Binder_ID'] for r in rows if has_md_for(r)}
    group_by = request.args.get('group', 'species')
    sort_by = request.args.get('sort', 'default')
    bubble = _bubble_groups(rows, group_by, sort_by, md_ids) if view == 'bubble' else None
    scatter_data = None
    if view == 'landscape':
        scatter_data = [{
            'id': r['Binder_ID'],
            'sid': r['Species_ID'],
            'sp': r['Scientific_Name'],
            'pid': r['Protein_ID'],
            'dg': round(r['Raw_Score'], 3),
            'pae': round(r['PAE_interaction'], 3),
            'plddt': round(r['pLDDT_binder'], 1) if r['pLDDT_binder'] is not None else None,
            'dsasa': round(r['dSASA_int'], 0) if r['dSASA_int'] is not None else 0,
            'qual': bool(r['Qualified']),
            'md': r['Binder_ID'] in md_ids,
        } for r in rows if r['Raw_Score'] is not None and r['PAE_interaction'] is not None]
    return render_template('binders.html', binders=rows, md_ids=md_ids, q=q, status=status, view=view,
                           bubble=bubble, scatter_data=scatter_data, group_by=group_by, sort_by=sort_by,
                           n_all=db.execute("SELECT COUNT(*) FROM Binder").fetchone()[0],
                           n_pass=db.execute("SELECT COUNT(*) FROM Binder WHERE Qualified=1").fetchone()[0],
                           n_fail=db.execute("SELECT COUNT(*) FROM Binder WHERE Qualified=0").fetchone()[0])


@app.route('/binders/<bid>')
def binder_detail(bid):
    db = get_db()
    b = db.execute("""
        SELECT b.*, sp.Scientific_Name, sp.Chinese_Name,
               p.ID_Accession, p.Design_Region
        FROM Binder b
        JOIN Species sp ON b.Species_ID = sp.Species_ID
        LEFT JOIN Target_Protein p ON b.Protein_ID = p.Protein_ID
        WHERE b.Binder_ID=?
    """, (bid,)).fetchone()
    if not b:
        return "未找到", 404
    num = _design_num(b['Structure_File'])
    has_md = bool(num and (b['Species_ID'], num) in _md_lookup())
    md_url = "/md/%s/%s" % (b['Species_ID'], b['Binder_ID']) if has_md else None
    md_thumbs = []
    if has_md:
        folder = os.path.join(MD_DIR, b['Species_ID'], num)
        for key, label in [('rmsd', 'RMSD'), ('hbond', 'Hydrogen Bonds'), ('rg', 'Radius of Gyration')]:
            if os.path.isfile(os.path.join(folder, key + '.png')):
                md_thumbs.append((key, label, "/static/md_plots/%s/%s/%s.png" % (b['Species_ID'], num, key)))

    # other binders designed against the same target protein
    siblings = db.execute("""SELECT Binder_ID, Raw_Score, Qualified FROM Binder
                             WHERE Protein_ID=? ORDER BY Qualified DESC, Raw_Score""",
                          (b['Protein_ID'],)).fetchall() if b['Protein_ID'] else []
    idx = next((i for i, s in enumerate(siblings) if s['Binder_ID'] == bid), None)
    prev_b = siblings[idx - 1] if idx else None
    next_b = siblings[idx + 1] if idx is not None and idx + 1 < len(siblings) else None

    return render_template('binder_detail.html', b=b, md_url=md_url, has_md=has_md,
                           md_thumbs=md_thumbs, siblings=siblings, prev_b=prev_b, next_b=next_b)


# ---------------------------------------------------------------------------
# MD 分析
# ---------------------------------------------------------------------------
@app.route('/md')
def md_list():
    db = get_db()
    items = []
    if os.path.isdir(MD_DIR):
        for sid in sorted(os.listdir(MD_DIR)):
            sd = os.path.join(MD_DIR, sid)
            if not os.path.isdir(sd):
                continue
            sp = db.execute("SELECT * FROM Species WHERE Species_ID=?", (sid,)).fetchone()
            designs = [x for x in os.listdir(sd) if os.path.isdir(os.path.join(sd, x))]
            png = sum(len([f for f in os.listdir(os.path.join(sd, d)) if f.endswith('.png')])
                      for d in designs)
            nb = db.execute("SELECT COUNT(*) FROM Binder WHERE Species_ID=?", (sid,)).fetchone()[0]
            items.append({'sid': sid, 'sp': sp, 'designs': len(designs), 'count': png,
                          'binders': nb})
    totals = {
        'species': len(items),
        'designs': sum(i['designs'] for i in items),
        'plots': sum(i['count'] for i in items),
        'binders': sum(i['binders'] for i in items),
    }
    return render_template('md.html', items=items, totals=totals)


@app.route('/md/<sid>')
def md_species(sid):
    db = get_db()
    sp = db.execute("SELECT * FROM Species WHERE Species_ID=?", (sid,)).fetchone()
    if not sp:
        return "未找到该菌种", 404
    have = _md_lookup()
    items = []
    for b in db.execute("""SELECT * FROM Binder WHERE Species_ID=?
                           ORDER BY Qualified DESC, Raw_Score""", (sid,)):
        num = _design_num(b['Structure_File'])
        has = bool(num and (sid, num) in have)
        count = 0
        if has:
            d = os.path.join(MD_DIR, sid, num)
            count = len([f for f in os.listdir(d) if f.endswith('.png')])
        items.append({'b': b, 'has_md': has, 'count': count})
    with_md = sum(1 for i in items if i['has_md'])
    return render_template('md_species.html', sp=sp, items=items, with_md=with_md)


@app.route('/md/<sid>/<bid>')
def md_binder(sid, bid):
    db = get_db()
    sp = db.execute("SELECT * FROM Species WHERE Species_ID=?", (sid,)).fetchone()
    b = db.execute("""
        SELECT b.*, p.ID_Accession, p.Design_Region
        FROM Binder b LEFT JOIN Target_Protein p ON b.Protein_ID = p.Protein_ID
        WHERE b.Binder_ID=? AND b.Species_ID=?
    """, (bid, sid)).fetchone()
    if not b or not sp:
        return "未找到", 404
    num = _design_num(b['Structure_File'])
    folder = os.path.join(MD_DIR, sid, num) if num else None
    available = {f[:-4] for f in os.listdir(folder) if f.endswith('.png')} \
        if (folder and os.path.isdir(folder)) else set()
    plots = []
    for key, title, desc in PLOT_META:
        url = "/static/md_plots/%s/%s/%s.png" % (sid, num, key) if key in available else None
        plots.append((key, title, desc, url))
    missing = len([1 for k, _, _, u in plots if not u])
    return render_template('md_detail.html', sp=sp, b=b, plots=plots, missing=missing)


# ---------------------------------------------------------------------------
# About
# ---------------------------------------------------------------------------
@app.route('/about')
def about():
    db = get_db()
    counts = {
        'species':  db.execute("SELECT COUNT(*) FROM Species").fetchone()[0],
        'proteins': db.execute("SELECT COUNT(*) FROM Target_Protein").fetchone()[0],
        'binders':  db.execute("SELECT COUNT(*) FROM Binder").fetchone()[0],
    }
    return render_template('about.html', c=counts,
                           repo_url=REPO_URL, repo_issues=REPO_URL + '/issues')


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', '0') == '1'
    print("=" * 50)
    print("  Gut Microbiota Binder Design Database")
    print("  http://127.0.0.1:%d" % port)
    print("=" * 50)
    app.run(debug=debug, host='0.0.0.0', port=port)
