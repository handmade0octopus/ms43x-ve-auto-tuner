"""TunerPro XDF parsing (tables, constants skipped; shared axes resolved via linkobjid)."""
import ast
import math
import re
import xml.etree.ElementTree as ET


def _evaluate(node, x):
    """Value of a parsed equation; only numbers, X and + - * / are known."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id in ('X', 'x'):
        return x
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _evaluate(node.operand, x)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = _evaluate(node.left, x), _evaluate(node.right, x)
        if isinstance(node.op, ast.Add):
            return a + b
        if isinstance(node.op, ast.Sub):
            return a - b
        if isinstance(node.op, ast.Mult):
            return a * b
        if isinstance(node.op, ast.Div):
            return a / b
    raise ValueError('unknown expression')


def _eq_scale(eq):
    """Multiplicative scale of a TunerPro MATH: '0.5 * X', 'X*0.5', 'X/2', '(X)/2'.
    None for everything that is not a plain positive scale (offsets, 1/X, ...)."""
    if not eq or not eq.strip():
        return 1.0
    eq = re.sub(r'(?<![\d.])0+(?=\d)', '', eq.strip())      # Python rejects '007'
    if len(eq) > 200:
        return None
    try:
        tree = ast.parse(eq, mode='eval').body
        scale = _evaluate(tree, 1.0)
        linear = all(math.isclose(_evaluate(tree, x), scale * x, rel_tol=1e-9, abs_tol=1e-12)
                     for x in (0.0, 2.0, 1000.0, 65535.0))
    except (SyntaxError, ValueError, ArithmeticError, RecursionError, MemoryError):
        return None
    return scale if linear and scale > 0 and math.isfinite(scale) else None


class AxisDef:
    def __init__(self):
        self.addr = None      # file address of breakpoint words
        self.n = 0
        self.scale = 1.0      # None: equation is not a plain scale
        self.equation = 'X'
        self.linkid = None    # uniqueid of shared axis table
        self.labels = None    # static labels fallback

    def read(self, bindata, big):
        if self.labels is not None:
            import numpy as np
            return np.array(self.labels, dtype=float)
        if self.addr is None or not self.n:
            return None
        import numpy as np
        dt = np.dtype(('>' if big else '<') + 'u2')
        b = bindata[self.addr:self.addr + 2 * self.n]
        if len(b) < 2 * self.n:
            return None
        return np.frombuffer(b, dtype=dt).astype(np.float64) * self.scale


class TableDef:
    def __init__(self):
        self.title = ''
        self.uniqueid = None
        self.addr = 0
        self.bits = 16
        self.rows = 0
        self.cols = 0
        self.scale = 1.0      # None: equation is not a plain scale
        self.equation = 'X'
        self.vmin = 0.0
        self.vmax = 65535.0
        self.axes = {'x': AxisDef(), 'y': AxisDef()}
        self.description = ''

    @property
    def nbytes(self):
        return (self.bits // 8) * self.rows * self.cols


def parse_xdf(path):
    """Parse an XDF file into (base_offset, {uniqueid: TableDef})."""
    with open(path, 'rb') as f:
        return parse_xdf_data(f.read())


def parse_xdf_data(data):
    """Parse XDF bytes into (base_offset, {uniqueid: TableDef})."""
    root = ET.fromstring(data)
    base = 0
    bo = root.find('.//BASEOFFSET')
    if bo is not None:
        try:
            # 'subtract' is a flag (the offset is subtracted from the addresses),
            # not a second number
            base = int(bo.get('offset'), 0)
            if int(bo.get('subtract') or '0', 0):
                base = -base
        except (TypeError, ValueError):
            base = 0

    tables = {}
    for t in root.findall('.//XDFTABLE'):
        title_el = t.find('title')
        title = (title_el.text or '').strip() if title_el is not None else ''
        z = t.find('XDFAXIS[@id="z"]')
        if z is None:
            continue
        ed = z.find('EMBEDDEDDATA')
        if ed is None or ed.get('mmedaddress') is None:
            continue

        td = TableDef()
        td.title = title
        td.uniqueid = t.get('uniqueid')
        td.addr = base + int(ed.get('mmedaddress'), 16)
        td.bits = int(ed.get('mmedelementsizebits', 16))
        td.rows = int(ed.get('mmedrowcount', 1))
        td.cols = int(ed.get('mmedcolcount', 1))

        eq = z.find('MATH')
        td.equation = (eq.get('equation') if eq is not None else None) or 'X'
        td.scale = _eq_scale(td.equation)
        for tag, attr in (('min', 'vmin'), ('max', 'vmax')):
            el = z.find(tag)
            if el is not None and el.text:
                try:
                    setattr(td, attr, float(el.text))
                except ValueError:
                    pass

        desc = t.find('description')
        if desc is not None and desc.text:
            td.description = ' '.join(desc.text.split())

        for axid in ('x', 'y'):
            ax = t.find(f'XDFAXIS[@id="{axid}"]')
            if ax is None:
                continue
            adef = td.axes[axid]
            ic = ax.find('indexcount')
            if ic is not None:
                adef.n = int(ic.text)
            ei = ax.find('embedinfo')
            if ei is not None and ei.get('linkobjid'):
                adef.linkid = ei.get('linkobjid')
            aed = ax.find('EMBEDDEDDATA')
            if aed is not None and aed.get('mmedaddress'):
                adef.addr = base + int(aed.get('mmedaddress'), 16)
            am = ax.find('MATH')
            adef.equation = (am.get('equation') if am is not None else None) or 'X'
            adef.scale = _eq_scale(adef.equation)
            if not adef.n:
                adef.n = td.cols if axid == 'x' else td.rows
            labs = ax.findall('LABEL')
            if labs and (adef.linkid is None and adef.addr is None):
                adef.labels = [float(l.get('value')) for l in labs]
        tables[td.uniqueid] = td
    return base, tables


VE_NUM_RE = re.compile(r'(?:^|[^a-z0-9])ve[ _\-]?(\d+)(?:[^a-z0-9]|$)', re.IGNORECASE)


def find_ve_family(tables):
    """Detect the VE table family: square 2D tables whose title contains ve<digits>."""
    fam = []
    for td in tables.values():
        if td.rows != td.cols or td.rows < 4 or td.bits != 16:
            continue
        m = VE_NUM_RE.search(td.title)
        if not m:
            continue
        if not (td.axes['x'].linkid or td.axes['x'].addr or td.axes['x'].labels):
            continue
        if not (td.axes['y'].linkid or td.axes['y'].addr or td.axes['y'].labels):
            continue
        fam.append((int(m.group(1)), td))
    fam.sort(key=lambda e: e[0])
    return [td for _, td in fam]


def resolve_axis(adef, tables):
    """Resolve a shared axis to its authoritative storage (linked table's z axis)."""
    if adef.linkid and adef.linkid in tables:
        src = tables[adef.linkid]
        a = AxisDef()
        a.addr = src.addr
        a.n = max(src.rows, src.cols)
        a.scale = src.scale
        a.equation = src.equation
        return a
    return adef


def unsupported_equation(family, tables):
    """(what, equation) of the first VE table or axis whose equation is not a plain
    scale, else None. Guessing a scale would write wrong values into the binary.
    Other maps of a definition may use any equation, they are never touched."""
    for td in family:
        if td.scale is None:
            return td.title, td.equation
    for axid, what in (('x', 'the RPM axis'), ('y', 'the MAP axis')):
        ax = resolve_axis(family[0].axes[axid], tables)
        if ax.scale is None:
            return what, ax.equation
    return None
