#!/usr/bin/env python3
"""Writes a Swift interface with what SwiftUI exports but leaves out of its public interface: members of public types, and hidden types.

usage: swift-interface.py <facts> <sdk>[:<sdk>...] <target triple> <output .swiftinterface>

<facts> is the output of header-dump --swift for SwiftUI and SwiftUICore. The first SDK is the one to compile against, and only symbols
that can be linked with all of them are declared. Whatever the compiler rejects, or gives another symbol name than the one that is
exported, is left out, as are the types for which the binary does not show how they are passed.
"""

import bisect, collections, json, os, re, subprocess, sys, tempfile

if len(sys.argv) != 5: sys.exit(__doc__)
facts_path, sdks, target, output = sys.argv[1:]
sdks = sdks.split(':'); sdk = sdks[0]
PLATFORMS = {'macos': ('macOS', '12.0'), 'ios': ('iOS', '15.0'), 'tvos': ('tvOS', '15.0'), 'watchos': ('watchOS', '8.0')}   # And the lowest deployment target to offer
platform, lowest = PLATFORMS[re.match(r'[a-z]+', target.split('-')[2])[0]]
version = re.search(r'[0-9.]+', target.split('-')[2])[0]
availability = f'{platform} {version}'

MODULE = 'SwiftUIPrivate'
TEMPORARY = tempfile.TemporaryDirectory(prefix='swift-interface-')
CACHE = TEMPORARY.name

class Unsupported(Exception): pass

# ---------------------------------------------------------------- input

exports, types, assoc = {}, {}, collections.defaultdict(dict)
sizes, noncopyable = {}, set()   # From the value witness tables that do not wait for the runtime to complete them
INCOMPLETE, NONCOPYABLE = 0x00400000, 0x00800000
for line in open(facts_path):
    p = line.rstrip('\n').split('\t')
    if p[0] == 'S': exports[p[2]] = (p[3], p[4])
    elif p[0] == 'T':
        types[p[3]] = dict(kind=p[2], super=p[4], params=int(p[5]), reqs=p[6], fields=[f.split('~') for f in p[7].split('|') if f])
        if p[8]:
            size, flags = map(int, p[8].split(','))
            if flags and not flags & INCOMPLETE: sizes[p[3]] = size
            if flags & NONCOPYABLE: noncopyable.add(p[3])
    elif p[0] == 'A':
        for a in p[4].split('|'):
            if '~' in a: assoc[p[2]].setdefault(*a.split('~', 1))

frameworks = f'{sdk}/System/Library/Frameworks'
def stubs(root): return ''.join(open(f'{root}/System/Library/Frameworks/{f}.framework/{f}.tbd').read() for f in ('SwiftUI', 'SwiftUICore'))
linkable = set.intersection(*(set(re.findall(r'\$s\w+', stubs(s))) for s in sdks))

def digest(module, *extra):
    with tempfile.NamedTemporaryFile(suffix='.json') as t:
        r = subprocess.run(['xcrun', 'swift-api-digester', '-dump-sdk', '-abi', '-module', module, '-sdk', sdk, '-target', target, '-module-cache-path', CACHE, '-o', t.name, *extra], capture_output=True, text=True)
        try: return json.load(open(t.name))['ABIRoot']
        except ValueError: sys.exit(r.stderr[-3000:])

def walk(node, internal=False):
    yield node
    for k in ('children', 'accessors'):
        for c in node.get(k, []): yield from walk(c, internal)

public_symbols, public_types, public_conformances = set(), {}, set()
for module in ('SwiftUI', 'SwiftUICore'):
    for n in walk(digest(module)):
        if n.get('mangledName'):
            public_symbols.add(n['mangledName'])
            if n['mangledName'].endswith('fc'): public_symbols.add(n['mangledName'][:-2] + 'fC')
        if n.get('kind') == 'TypeDecl' and n.get('usr', '').startswith('s:'):
            m = n['usr'][2:]
            sig = n.get('sugared_genericSig') or n.get('genericSig') or ''
            names = [x.strip() for x in re.split(r'\bwhere\b', sig.strip('<>'))[0].split(',') if x.strip()]
            if m not in public_types: public_types[m] = dict(module=n['moduleName'], kind=n['declKind'], params=names, frozen='Frozen' in n.get('declAttributes', []))
            for c in n.get('conformances', []): public_conformances.add((m, c.get('mangledName', '')[2:]))

# Declared in the interface but unavailable on this platform, or internal: a second declaration would clash with the first
declared_names = set()
for f in ('SwiftUI', 'SwiftUICore'):
    folder = f'{frameworks}/{f}.framework/Modules/{f}.swiftmodule'
    for i in os.listdir(folder):
        if i.startswith('arm64') and ('simulator' in i) == ('simulator' in target) and i.endswith('.swiftinterface') and 'macabi' not in i:
            declared_names |= set(re.findall(r'\b(?:struct|enum|class|protocol|actor) (\w+)', open(f'{folder}/{i}').read()))

# ---------------------------------------------------------------- demangling

class Node:
    __slots__ = ('kind', 'text', 'kids')
    def __init__(s, kind, text): s.kind, s.text, s.kids = kind, text, []
    def __getitem__(s, i): return s.kids[i]
    def first(s, *kinds): return next((k for k in s.kids if k.kind in kinds), None)

trees = {}
def demangle(symbols):
    symbols = [s for s in dict.fromkeys(symbols) if s not in trees]
    if not symbols: return
    out = subprocess.run(['xcrun', 'swift-demangle', '-tree-only'], input='\n'.join(symbols) + '\n', capture_output=True, text=True).stdout
    for chunk in out.split('Demangling for ')[1:]:
        lines = chunk.split('\n'); stack = []; root = None
        for l in lines[1:]:
            m = re.match(r'( *)kind=(\w+)(?:, (?:text="(.*)"|index=(\d+)))?$', l)
            if not m: continue
            n = Node(m[2], m[3] if m[3] is not None else m[4]); d = len(m[1]) // 2
            del stack[d:]
            if stack: stack[-1].kids.append(n)
            else: root = n
            stack.append(n)
        trees[lines[0]] = root

DECL = re.compile(r'(F|FZ|fC|vg|vgZ|vs|vsZ|vM|vMZ|ig|igZ|is|isZ|Mc|WC)$')
wanted = [s for s in exports if DECL.search(s)]
type_strings = set()
for m, t in types.items():
    type_strings.add(m); type_strings.add(t['super'])
    for r in t['reqs'].split('|'):
        if r: a, _, b = r.split('~'); type_strings |= {a, b}
    for f in t['fields']: type_strings.add(f[2])
for (_, op) in exports.values():
    for r in op.split('|'):
        if r: a, _, b = r.split('~'); type_strings |= {a, b}
for a in assoc.values(): type_strings |= set(a.values())
type_strings -= {'', '?'}
demangle(wanted + [f'$s{t}D' for t in type_strings])

def type_tree(m):
    t = trees.get(f'$s{m}D')
    if m in ('', '?') or t is None or not t.kids or t[0].kind != 'TypeMangling': raise Unsupported('type ' + m)
    return t[0][0]

# ---------------------------------------------------------------- naming

NOMINAL = {'Structure': 'V', 'Enum': 'O', 'Class': 'C', 'Protocol': 'P'}
KEYWORDS = set('associatedtype class deinit enum extension fileprivate func import init inout internal let open operator private precedencegroup protocol public rethrows static struct subscript typealias var break case catch continue default defer do else fallthrough for guard if in repeat return throw switch where while as false is nil self Self super throws true try Type Protocol'.split())
def name(s):
    if s is None: raise Unsupported('name')
    return f'`{s}`' if s in KEYWORDS else s

def nominal_path(n):
    """Module and [(identifier, kind letter)] of a nominal type node"""
    if n.kind == 'Type': return nominal_path(n[0])
    if n.kind.startswith('BoundGeneric'): return nominal_path(n[0])
    if n.kind == 'Extension': return nominal_path(n[1])
    if n.kind == 'Module': return n.text, []
    if n.kind not in NOMINAL or len(n.kids) < 2 or n[1].kind != 'Identifier': raise Unsupported('nominal ' + n.kind)
    m, p = nominal_path(n[0])
    return m, p + [(n[1].text, NOMINAL[n.kind])]

by_path = {}
def path_key(module, path): return module + '.' + '.'.join(x for x, _ in path)
for m in types:
    try: mod, p = nominal_path(type_tree(m)); by_path[path_key(mod, p)] = m
    except Unsupported: pass
demangle([f'$s{m}D' for m in public_types])
public_paths = {}
for m in public_types:
    try: mod, p = nominal_path(type_tree(m)); public_paths[path_key(mod, p)] = m
    except Unsupported: pass

FROZEN_STORAGE_SAFE = {'Swift.Array', 'Swift.Dictionary', 'Swift.Set'}   # reference storage: the element type does not change how they are passed

def is_hidden(module, path): return module == 'SwiftUI' and path_key(module, path) not in public_paths

# ---------------------------------------------------------------- how hidden value types are passed

symbols_sorted = sorted(exports)
def symbols_of(m):
    i = bisect.bisect_left(symbols_sorted, '$s' + m)
    while i < len(symbols_sorted) and symbols_sorted[i].startswith('$s' + m): yield symbols_sorted[i]; i += 1

def unwrap(tree):
    """(entity, static, wrapper kind) of a demangled declaration"""
    n = tree[0]; static = False; accessor = None
    if n.kind == 'Static': static = True; n = n[0]
    if n.kind in ('Getter', 'Setter', 'ModifyAccessor'): accessor = n.kind; n = n[0]
    return n, static, accessor

members = collections.defaultdict(list)   # mangled type -> [(symbol, entity, static, accessor)]
def owner_of(entity):
    c = entity[0]
    if c.kind == 'Extension': c = c[1]
    if c.kind == 'Type': c = c[0]
    mod, p = nominal_path(c)
    k = path_key(mod, p)
    return by_path.get(k) or public_paths.get(k)
for s in wanted:
    t = trees.get(s)
    if t is None or not t.kids or s.endswith('Mc') or s.endswith('WC'): continue
    try:
        e, static, acc = unwrap(t)
        if e.kind not in ('Function', 'Variable', 'Subscript', 'Allocator'): continue
        o = owner_of(e)
        if o: members[o].append((s, e, static, acc))
    except (Unsupported, IndexError): pass

layout = {}   # hidden type -> 'indirect', 'empty', 'frozen', 'reference', 'resilient' (enum), 'unknown'
enum_cases = collections.defaultdict(list)
for s in wanted:
    if s.endswith('WC') and trees.get(s):
        e = trees[s][0][0]
        try: o = owner_of(e); enum_cases[o].append((s, e)) if o else None
        except (Unsupported, IndexError): pass

def exact_layout(m, seen=()):
    """Whether a type has nothing hidden stored by value, so that the compiler computes the same layout from the interface"""
    try: tree = type_tree(m)
    except Unsupported: return False
    def ok(n):
        if n.kind in ('FunctionType', 'NoEscapeFunctionType', 'Metatype', 'Class', 'BoundGenericClass', 'ExistentialMetatype', 'ProtocolList', 'ProtocolListWithAnyObject', 'Protocol'): return True
        if n.kind in NOMINAL:
            mod, p = nominal_path(n)
            if not is_hidden(mod, p): return True
            h = by_path.get(path_key(mod, p))
            return h is not None and h not in seen and classify(h, seen + (h,)) == 'frozen'
        return all(ok(k) for k in n.kids)
    return ok(tree)

def classify(m, seen=()):
    if m in layout: return layout[m]
    t = types[m]; r = 'unknown'
    if t['kind'] == 'class': r = 'reference'
    elif t['kind'] == 'enum':
        if m in enum_cases or not t['fields']: r = 'resilient'
        elif t['params'] == 0 and all(f[2] == '' or exact_layout(f[2], seen) for f in t['fields']): r = 'frozen'
    else:
        size = sizes.get(m); fields = {f[0]: f[2] for f in t['fields']}
        votes = collections.Counter(); direct = False
        for s, e, static, acc in members.get(m, []):
            v = exports[s][0]
            if e.kind == 'Variable' and acc == 'Getter' and not static:
                votes[v] += 1
                if v == 'D' and e[1].text in fields and re.match(r'(S[a-zA-Z]|12CoreGraphics|So|s)', fields[e[1].text]): direct = True
            elif e.kind == 'Allocator': votes[v] += 1 if v in 'IM' else 0
        indirect = votes['I'] + votes['M'] > 0
        if size == 0 and t['params'] == 0: r = 'empty'
        elif t['params'] and (indirect or any(re.fullmatch(r'x|q_|q\d+_', f[2]) for f in t['fields'])): r = 'indirect'
        elif indirect: r = 'indirect'
        elif direct and t['params'] == 0 and all(exact_layout(f[2], seen) for f in t['fields']): r = 'frozen'
    layout[m] = r
    return r
for m in types:
    if m in public_types: continue
    try: root = nominal_path(type_tree(m))[1]
    except Unsupported: root = [('', '')]
    if path_key('SwiftUI', root[:1]) not in public_paths and root[0][0] in declared_names: layout[m] = 'declared'
    elif root[-1][0].startswith('$') or root[-1][0] == '': layout[m] = 'unknown'
    elif m in noncopyable: layout[m] = 'noncopyable'
    else: classify(m)
USABLE = {'indirect', 'empty', 'frozen', 'reference', 'resilient'}

# ---------------------------------------------------------------- printing types

excluded = set()   # declarations the compiler rejected
needed = set()

class Scope:
    def __init__(s, params): s.params = params; s.opaque = None; s.own = 0; s.packs = set()
    def generic(s, depth, index):
        if (depth, index) in s.params: return s.params[(depth, index)]
        return f'G{depth}_{index}'

def generic_params(m):
    """Names of the generic parameters of a type and the types around it: {(depth, index): name}"""
    out = {}; mod, p = nominal_path(type_tree(m)); depth = 0; total = 0
    for i in range(1, len(p) + 1):
        k = path_key(mod, p[:i]); q = public_paths.get(k) or by_path.get(k)
        if q in public_types: names = public_types[q]['params']
        elif q in types: names = [f'T{j}' for j in range(types[q]['params'])]
        else: names = []
        own = names[total:] if len(names) >= total else []
        for j, x in enumerate(own): out[(depth, j)] = x.replace('each ', '')
        if own: depth += 1; total += len(own)
    return out, depth

def type_name(n):
    mod, p = nominal_path(n); k = path_key(mod, p)
    if mod == '__C':
        return renamed.get(p[-1][0], p[-1][0])
    if mod == 'SwiftUI':
        root = path_key(mod, p[:1])
        if k in public_paths: return public_types[public_paths[k]]['module'] + '.' + '.'.join(name(x) for x, _ in p)
        m = by_path.get(k)
        if m is None or m in excluded: raise Unsupported('hidden ' + k)
        if m in public_types: raise Unsupported(k)
        needed.add(m)
        if len(p) > 1: type_name_check(mod, p[:-1])
        prefix = public_types[public_paths[root]]['module'] if root in public_paths else MODULE
        return prefix + '.' + '.'.join(name(x) for x, _ in p)
    return mod + '.' + '.'.join(name(x) for x, _ in p)

def type_name_check(mod, p):
    k = path_key(mod, p)
    if k in public_paths: return
    m = by_path.get(k)
    if m is None or m in excluded: raise Unsupported('hidden ' + k)
    needed.add(m)
    if len(p) > 1: type_name_check(mod, p[:-1])

def by_value(n, scope, result=False):
    """Refuses hidden types whose calling convention is not known where they are passed by value"""
    if n.kind in ('Type', 'InOut', 'Owned', 'TupleElement', 'Tuple', 'ArgumentTuple', 'ReturnType') or n.kind.startswith('BoundGeneric') or n.kind == 'TypeList':
        if n.kind == 'InOut': return
        if n.kind.startswith('BoundGeneric'):
            mod, p = nominal_path(n)
            if path_key(mod, p) in FROZEN_STORAGE_SAFE or n.kind == 'BoundGenericClass': return
            by_value(n[0], scope, result)
            for k in n[1].kids: by_value(k, scope, False)
            return
        for k in n.kids: by_value(k, scope, result)
    elif n.kind in ('FunctionType', 'NoEscapeFunctionType'):
        for k in n.kids:
            if k.kind in ('ArgumentTuple', 'ReturnType'): by_value(k, scope, k.kind == 'ReturnType')
    elif n.kind in ('Structure', 'Enum'):
        mod, p = nominal_path(n)
        if is_hidden(mod, p):
            m = by_path.get(path_key(mod, p)); l = layout.get(m, 'unknown')
            if l == 'unknown' or (l == 'empty' and not result): raise Unsupported(f'convention of {path_key(mod, p)}')

def param_ref(n): return int(n[0].text), int(n[1].text)

def function_type(n, scope, prefix=''):
    attrs = ''; effects = ''; args = ret = None
    for k in n.kids:
        if k.kind == 'ArgumentTuple': args = k
        elif k.kind == 'ReturnType': ret = k
        elif k.kind == 'ConcurrentFunctionType': attrs += '@Sendable '
        elif k.kind == 'GlobalActorFunctionType': attrs += '@' + ty(k[0], scope) + ' '
        elif k.kind == 'AsyncAnnotation': effects += ' async'
        elif k.kind == 'ThrowsAnnotation': effects += ' throws'
        elif k.kind == 'TypedThrowsAnnotation': effects += f' throws({ty(k[0], scope)})'
        else: raise Unsupported(k.kind)
    inner = args[0][0] if args[0].kind == 'Type' else args[0]
    if inner.kind == 'Tuple':
        a = []
        for e in inner.kids:
            t = e.first('Type')
            if t is None: raise Unsupported('tuple')
            a.append(ty(t, scope) + ('...' if e.first('VariadicMarker') else ''))
    else: a = [ty(inner, scope)]
    ordered = (' async' if ' async' in effects else '') + effects.replace(' async', '')
    return f'{attrs}({", ".join(a)}){ordered} -> {ty(ret[0], scope)}'

def ty(n, scope):
    k = n.kind
    if k == 'Type': return ty(n[0], scope)
    if k in NOMINAL:
        s = type_name(n)
        return 'any ' + s if k == 'Protocol' else s
    if k.startswith('BoundGeneric') and k != 'BoundGenericTypeAlias':
        mod, p = nominal_path(n)
        args = [ty(a, scope) for a in n[1].kids]
        base = path_key(mod, p)
        if base == 'Swift.Optional':
            a = args[0]; return (f'({a})' if '->' in a or a.startswith(('any ', 'some ', '@')) or '&' in a else a) + '?'
        if base == 'Swift.Array': return f'[{args[0]}]'
        # Arguments of enclosing generic types are not where the last name is
        inner = n[0][0] if n[0].kind == 'Type' else n[0]
        def spelled(x):
            if x.kind == 'Type': return spelled(x[0])
            if x.kind.startswith('BoundGeneric'): return spelled(x[0]) + '<' + ', '.join(ty(a, scope) for a in x[1].kids) + '>'
            if x.kind in NOMINAL and any(q.kind.startswith('BoundGeneric') for q in x.kids[:1]): return spelled(x[0]) + '.' + name(x[1].text)
            return type_name(x)
        return spelled(inner) + '<' + ', '.join(args) + '>'
    if k in ('FunctionType', 'NoEscapeFunctionType'): return function_type(n, scope)
    if k == 'Tuple':
        a = []
        for e in n.kids:
            l = e.first('TupleElementName'); t = e.first('Type')
            if t is None or e.first('VariadicMarker'): raise Unsupported('tuple')
            a.append((name(l.text) + ': ' if l else '') + ty(t, scope))
        return '(' + ', '.join(a) + ')'
    if k == 'DependentGenericParamType':
        d, i = param_ref(n); s = scope.generic(d, i)
        return ('each ' + s) if (d, i) in scope.packs else s
    if k == 'DependentMemberType': return ty(n[0], scope) + '.' + name(n[1][0].text if n[1].kids else n[1].text)
    if k in ('ProtocolList', 'ProtocolListWithAnyObject', 'ProtocolListWithClass'):
        lst = n.first('TypeList') or (n[0].first('TypeList') if n[0].kind == 'ProtocolList' else None)
        parts = [type_name(p) for p in lst.kids] if lst else []
        if k == 'ProtocolListWithAnyObject' and not parts: return 'Swift.AnyObject'
        if k == 'ProtocolListWithAnyObject': parts.append('Swift.AnyObject')
        if k == 'ProtocolListWithClass': parts.insert(0, ty(n[1], scope))
        return 'any ' + ' & '.join(parts) if parts else 'Any'
    if k in ('Metatype', 'ExistentialMetatype'):
        t = ty(n.kids[-1], scope)
        if k == 'ExistentialMetatype': return t + '.Type' if '&' not in t else 'any (' + t[4:] + ').Type'
        return (f'({t})' if t.startswith('any ') or '->' in t else t) + '.Type'
    if k == 'TypeAlias' and n[0].kind == 'Module' and n[0].text == '__C': return renamed.get(n[1].text, re.sub(r'Ref$', '', n[1].text))
    if k == 'InOut': return 'inout ' + ty(n[0], scope)
    if k == 'Owned': return '__owned ' + ty(n[0], scope)
    if k == 'OpaqueReturnType':
        if scope.opaque is None or len(n.kids) != 1: raise Unsupported('opaque')
        return scope.opaque
    if k == 'PackExpansion': return 'repeat ' + ty(n[0], scope)
    if k == 'DynamicSelf': return 'Self'
    raise Unsupported(k)

def requirement(n, scope):
    k = n.kind
    if k == 'DependentGenericConformanceRequirement':
        r = n[1]
        while r.kind == 'Type': r = r[0]
        return f'{ty(n[0], scope)} : {type_name(r)}'
    if k == 'DependentGenericSameTypeRequirement': return f'{ty(n[0], scope)} == {ty(n[1], scope)}'
    if k == 'DependentGenericLayoutRequirement' and n[1].text == 'C': return f'{ty(n[0], scope)} : Swift.AnyObject'
    raise Unsupported(k)

def signature(sig, scope, depth):
    """Own generic parameters of a function and its requirements"""
    if sig is None: return '', []
    counts = [int(k.text) for k in sig.kids if k.kind == 'DependentGenericParamCount']
    for k in sig.kids:
        if k.kind == 'DependentGenericParamPackMarker': scope.packs.add(param_ref(k[0][0] if k[0].kind == 'Type' else k[0]))
    reqs = [requirement(k, scope) for k in sig.kids if k.kind not in ('DependentGenericParamCount', 'DependentGenericParamPackMarker')]
    own = [('each ' if (depth, i) in scope.packs else '') + scope.generic(depth, i) for i in range(counts[-1])] if counts else []
    return ('<' + ', '.join(own) + '>' if own else ''), reqs

def opaque_type(symbol, tree_type, scope, depth_params):
    """`some P & Q` from the requirements recorded with the opaque type"""
    op = exports[symbol + 'QOMQ'][1]
    if not op: raise Unsupported('opaque')
    rows = []
    for r in op.split('|'):
        a, k, b = r.split('~')
        rows.append((type_tree(a), int(k), b))
    def root(n):
        while n.kind in ('Type', 'DependentMemberType'): n = n[0]
        return param_ref(n) if n.kind == 'DependentGenericParamType' else (-1, -1)
    deepest = max(root(a)[0] for a, _, _ in rows)
    if deepest != depth_params: raise Unsupported('opaque')
    protos = []
    for a, k, b in rows:
        d, i = root(a)
        if d != deepest: continue
        while a.kind == 'Type': a = a[0]
        if i != 0 or a.kind != 'DependentGenericParamType' or k != 0: raise Unsupported('opaque constraint')
        protos.append(type_name(type_tree(b)))
    return 'some ' + ' & '.join(protos)

# ---------------------------------------------------------------- printing declarations

def parameters(fn, labels, scope):
    args = fn.first('ArgumentTuple'); inner = args[0]
    while inner.kind == 'Type': inner = inner[0]
    items = [(e, e.first('Type')) for e in inner.kids] if inner.kind == 'Tuple' else [(None, inner)]
    if labels and len(labels) != len(items): raise Unsupported('labels')
    out = []
    for i, (e, t) in enumerate(items):
        if t is None: raise Unsupported('parameter')
        by_value(t, scope)
        x = t
        while x.kind == 'Type': x = x[0]
        s = ty(t, scope)
        if x.kind == 'FunctionType' : s = '@escaping ' + s
        if e is not None and e.first('VariadicMarker'): s += '...'
        l = labels[i] if labels else '_'
        out.append(f'{l} a{i}: {s}')
    return ', '.join(out)

def find_function(n):
    """(function type, signature) below a Type node"""
    while n.kind == 'Type': n = n[0]
    sig = None
    if n.kind == 'DependentGenericType': sig = n[0]; n = n[1]
    while n.kind == 'Type': n = n[0]
    return n, sig

def label_list(e):
    l = e.first('LabelList')
    return [('_' if k.kind == 'FirstElementMarker' else ('`%s`' % k.text if k.text in ('inout', 'var', 'let') else k.text)) for k in l.kids] if l else []

def effects(fn):
    r = ''
    for k in fn.kids:
        if k.kind == 'AsyncAnnotation': r = ' async' + r
        elif k.kind == 'ThrowsAnnotation': r += ' throws'
        elif k.kind in ('ArgumentTuple', 'ReturnType'): pass
        else: raise Unsupported(k.kind)
    return r

def where(reqs): return ' where ' + ', '.join(reqs) if reqs else ''

class Decl:
    def __init__(s, key, text, symbols):
        if key in forced:
            # The original is in the type itself and this is an extension in another module, which would be a different symbol
            if text.endswith('}') and ' { get' in text:
                head, body = text.rsplit(' { get', 1); mutation = 'nonmutating ' if 'nonmutating' in body else ''
                text = head + f' {{ @_silgen_name("{symbols[0]}") get' + (f' @_silgen_name("{symbols[1]}") {mutation}set @_silgen_name("{symbols[2]}") {mutation}_modify' if len(symbols) == 3 else '') + ' }'
            else: text = f'@_silgen_name("{symbols[0]}") ' + text
        if key in modifier: text = text.replace('public ', f'{modifier[key]} public ', 1)
        s.key, s.text, s.symbols = key, text, symbols

def origin(c): return 'E' if c.kind == 'Extension' else ''

def member_decls(m):
    """Yields (where clause of the extension, Decl) for the hidden members of a type"""
    public = m in public_types
    kind = {'Struct': 'struct', 'Enum': 'enum', 'Class': 'class', 'Protocol': 'protocol'}.get(public_types[m]['kind']) if public else types[m]['kind']
    params, depth = generic_params(m) if kind != 'protocol' else ({(0, 0): 'Self'}, 1)
    value = kind in ('struct', 'enum')
    if public and not m.startswith('7SwiftUI'):
        # Types of other frameworks: Foundation's are resilient, while the standard library's and those from C are passed in registers
        small_frozen = value and m.startswith(('S', 's', '12CoreGraphics')) and m not in ('So17CGAffineTransformV', 'So13CATransform3DV')
    elif public: small_frozen = value and public_types[m]['frozen'] and not (sizes.get(m, 0) > 32) and not any(re.fullmatch(r'x|q_|q\d+_', f[2]) for f in types.get(m, {'fields': []})['fields'])
    else: small_frozen = layout[m] == 'frozen'
    if not public and layout[m] not in USABLE: return
    variables = collections.OrderedDict()
    for s, e, static, acc in members.get(m, []):
        if s in public_symbols or exports[s][0] == 'U' or s not in linkable or s in excluded: continue
        if acc:
            key = (static, e.kind, s[:re.search(r'(vg|vs|vM|ig|is)Z?$', s).start()])
            variables.setdefault(key, {})[acc] = (s, e); continue
        try:
            ext = []
            c = e[0]
            if c.kind == 'Extension':
                scope0 = Scope(params)
                if len(c.kids) > 2: ext = signature(c[2], scope0, -1)[1]
            scope = Scope(dict(params))
            if e.kind == 'Allocator':
                fn, sig = find_function(e.first('Type')); gen, reqs = signature(sig, scope, depth)
                ps = parameters(fn, label_list(e), scope); by_value(fn.first('ReturnType'), scope, True)
                r = fn.first('ReturnType')[0]
                while r.kind == 'Type': r = r[0]
                failable = '?' if r.kind == 'BoundGenericEnum' and nominal_path(r)[1][-1][0] == 'Optional' else ''
                yield where(ext), origin(c), Decl(s, f'public init{failable}{gen}({ps}){effects(fn)}{where(reqs)}', [s])
                continue
            fn, sig = find_function(e.first('Type')); gen, reqs = signature(sig, scope, depth)
            if fn.kind != 'FunctionType': raise Unsupported('function')
            ident = e[1]
            if ident.kind == 'Identifier': fname = name(ident.text)
            elif ident.kind == 'InfixOperator': fname = ident.text + ' '
            else: raise Unsupported(ident.kind)
            labels = label_list(e)
            r = fn.first('ReturnType')[0]
            if s + 'QOMQ' in exports: scope.opaque = opaque_type(s, r, scope, depth + bool(gen))
            ps = parameters(fn, labels, scope); by_value(r, scope, True); rt = ty(r, scope)
            use = exports[s][0]; void = rt == '()'
            mods = 'static ' if static else ''
            if value and not static:
                if small_frozen:
                    if use == '-': raise Unsupported('self')
                    if use in 'IM': mods = 'mutating '
                elif use == 'M' or void: mods = 'mutating '
            elif kind == 'protocol' and not static and (void or use == 'M'): mods = 'mutating '
            elif kind == 'class' and s + 'Tj' not in exports and c.kind != 'Extension': mods += 'final ' if not static else ''
            yield where(ext), origin(c), Decl(s, f'public {mods}func {fname}{gen}({ps}){effects(fn)}' + ('' if void else f' -> {rt}') + where(reqs), [s])
        except Unsupported as x: skipped[str(x).split(' ')[0]] += 1
        except (IndexError, TypeError, ValueError, AttributeError) as x: skipped['shape'] += 1
    for (static, vkind, prefix), acc in variables.items():
        if 'Getter' not in acc: continue
        s, e = acc['Getter']
        try:
            ext = []; c = e[0]
            if c.kind == 'Extension' and len(c.kids) > 2: ext = signature(c[2], Scope(params), -1)[1]
            scope = Scope(dict(params)); symbols = [s]
            settable = 'Setter' in acc and 'ModifyAccessor' in acc
            setter = 'set'
            if value and not static and small_frozen:
                if settable:
                    u = exports[acc['Setter'][0]][0]
                    if u == 'D': setter = 'nonmutating set'
                    elif u == '-': settable = False
            if settable: symbols += [acc['Setter'][0], acc['ModifyAccessor'][0]]
            body = '{ get ' + setter + ' }' if settable else '{ get }'
            t = e.first('Type')
            if vkind == 'Variable':
                if s + 'QOMQ' in exports or prefix + 'vpQOMQ' in exports:
                    scope.opaque = opaque_type(s if s + 'QOMQ' in exports else prefix + 'vp', t, scope, depth); settable = False; symbols = [s]; body = '{ get }'
                field = None
                if not public and layout[m] == 'frozen' and not static:
                    field = next((f for f in types[m]['fields'] if f[0] == e[1].text), None)
                    if field: continue   # Declared with the storage
                by_value(t, scope, True)
                mods = 'static ' if static else ''
                if kind == 'class' and not static and s + 'Tj' not in exports and c.kind != 'Extension': mods = 'final '
                yield where(ext), origin(c), Decl(s, f'public {mods}var {name(e[1].text)}: {ty(t, scope)} {body}', symbols)
            else:
                fn, sig = find_function(t); gen, reqs = signature(sig, scope, depth)
                ps = parameters(fn, label_list(e), scope); r = fn.first('ReturnType')[0]; by_value(r, scope, True)
                yield where(ext), origin(c), Decl(s, f'public {"static " if static else ""}subscript{gen}({ps}) -> {ty(r, scope)}{where(reqs)} {body}', symbols)
        except Unsupported as x: skipped[str(x).split(' ')[0]] += 1
        except (IndexError, TypeError, ValueError, AttributeError) as x: skipped['shape'] += 1

conformances = collections.defaultdict(list)
for s in wanted:
    if not s.endswith('Mc') or s not in trees or trees[s] is None: continue
    try:
        c = trees[s][0].first('ProtocolConformance'); n = c[0]; sig = None
        while n.kind == 'Type': n = n[0]
        if n.kind == 'DependentGenericType': sig = n[0]; n = n[1]
        m = by_path.get(path_key(*nominal_path(n)))
        if m and m not in public_types: conformances[m].append((s, c, sig))
    except (Unsupported, IndexError, AttributeError): pass

NO_CONFORMANCE = {'Swift.Copyable', 'Swift.Escapable', 'Swift.BitwiseCopyable', 'Swift._ObjectiveCBridgeable'}

def type_lines(m, indent=''):
    """The declaration of a hidden type with its members"""
    t = types[m]; mod, p = nominal_path(type_tree(m)); params, depth = generic_params(m); scope = Scope(params); l = layout[m]
    outer = 0
    if len(p) > 1:
        k = path_key(mod, p[:-1]); q = public_paths.get(k) or by_path.get(k); outer = len(public_types[q]['params']) if q in public_types else types[q]['params']
    own = [f'T{i}' for i in range(outer, t['params'])]
    reqs = []
    for r in t['reqs'].split('|'):
        if not r: continue
        a, k, b = r.split('~'); a, b = type_tree(a), type_tree(b)
        while b.kind == 'Type': b = b[0]
        if k == '0': reqs.append(f'{ty(a, scope)} : {type_name(b)}')
        elif k == '1': reqs.append(f'{ty(a, scope)} == {ty(b, scope)}')
        elif k == '2': reqs.append(f'{ty(a, scope)} : {ty(b, scope)}')
        else: raise Unsupported('requirement')
    if outer: reqs = [r for r in reqs if any(x in r for x in own)]
    sup = ''
    if t['kind'] == 'class' and t['super']: sup = ' : ' + ty(type_tree(t['super']), scope)
    head = ('@frozen ' if l == 'frozen' else '') + f'public {t["kind"]} {name(p[-1][0])}' + ('<' + ', '.join(own) + '>' if own else '') + sup + where(reqs)
    lines = [(m, indent + head + ' {')]
    if t['kind'] == 'enum':
        order = {f[0]: i for i, f in enumerate(t['fields'])}
        if l == 'resilient':
            for s, e in sorted(enum_cases.get(m, []), key=lambda x: order.get(x[1][1].text, 999)):
                fn, _ = find_function(e.first('Type')); payload = ''
                while fn.kind == 'Type': fn = fn[0]
                # Self.Type -> (payload) -> Self
                if fn.kind == 'FunctionType':
                    r = fn.first('ReturnType')[0]
                    while r.kind == 'Type': r = r[0]
                    if r.kind == 'FunctionType':
                        a = r.first('ArgumentTuple')[0]
                        while a.kind == 'Type': a = a[0]
                        labels = label_list(e); items = [x.first('Type') for x in a.kids] if a.kind == 'Tuple' else [a]
                        for x in items: by_value(x, scope)
                        payload = '(' + ', '.join((labels[i] + ': ' if labels and labels[i] != '_' else '') + ty(x, scope) for i, x in enumerate(items)) + ')'
                ind = 'indirect ' if any(f[0] == e[1].text and f[1] == 'indirect' for f in t['fields']) else ''
                lines.append((m, f'{indent}  {ind}case {name(e[1].text)}{payload}'))
        else:
            for f in t['fields']:
                payload = ''
                if f[2]:
                    s = ty(type_tree(f[2]), scope); payload = s if s.startswith('(') and s.endswith(')') and '->' not in s else f'({s})'
                lines.append((m, f'{indent}  {"indirect " if f[1] == "indirect" else ""}case {name(f[0])}{payload}'))
    elif l == 'frozen':
        getters = {e[1].text: s for s, e, st, acc in members.get(m, []) if acc == 'Getter' and not st and e.kind == 'Variable'}
        for f in t['fields']:
            fname = f[0]
            if not re.fullmatch(r'\w+', fname): raise Unsupported('field')
            lines.append((m, f'{indent}  {"public" if fname in getters else "internal"} {f[1]} {name(fname)}: {ty(type_tree(f[2]), scope)}'))
    lines += member_lines(m, indent + '  ', True)
    lines.append((m, indent + '}'))
    return lines

def member_lines(m, indent, inside):
    """Members without extra constraints; the constrained ones are returned by constrained_members"""
    return [(d.key, indent + d.text) for w, o, d in all_members[m] if w == '' and o == '']

all_members = {}; skipped = collections.Counter(); decl_symbols = {}

def generate():
    global all_members
    needed.clear(); skipped.clear(); all_members = {}; decl_symbols.clear()
    order = sorted(set(types) | set(public_types))
    def load(m):
        if m in all_members: return
        try: all_members[m] = list(member_decls(m))
        except Unsupported: all_members[m] = []
        for _, _, d in all_members[m]: decl_symbols[d.key] = d.symbols
    blocks = {}
    for m in order:
        if m in public_types: load(m)
    # Every hidden type that can be used, and whatever they mention
    hidden = [m for m in types if m not in public_types and m not in excluded and layout[m] in USABLE and '$s' + m + 'Ma' in linkable]
    for m in hidden: needed.add(m)
    bodies = {}
    while True:
        todo = [m for m in needed if m not in bodies]
        if not todo: break
        for m in todo:
            load(m)
            try: bodies[m] = type_lines(m)
            except (Unsupported, IndexError, KeyError) as x: bodies[m] = None; skipped['type'] += 1; bad.add(m)
    return bodies

HEADER = f'''// swift-interface-format-version: 1.0
// swift-module-flags: -target {target} -enable-objc-interop -enable-library-evolution -swift-version 5 -module-name {MODULE} -module-abi-name SwiftUI
'''
IMPORTS = ['Accessibility', 'AppKit', 'Combine', 'CoreData', 'CoreGraphics', 'CoreText', 'CoreTransferable', 'DeveloperToolsSupport', 'Foundation', 'Metal', 'Observation', 'OSLog', 'QuartzCore', 'Spatial', 'Swift', 'SwiftUI', 'Symbols', 'UIKit', 'UniformTypeIdentifiers', 'WatchKit', '_Concurrency', 'os', 'simd']
IMPORTS = [i for i in IMPORTS if i in ('Swift', '_Concurrency', 'simd', 'os', 'Observation') or os.path.isdir(f'{frameworks}/{i}.framework')]

# Decides whether the compiler takes an extension for a part of the type itself, which shows in the names of the symbols:
# it does so for SwiftUI's own types when the extension claims to come from SwiftUI, and for the types declared here when it does not
MOVED = f'@_originallyDefinedIn(module: "SwiftUI", {availability.split()[0]} 99.0)'

def render(bodies):
    out = [('', l) for l in HEADER.strip().split('\n') + ['import ' + i for i in IMPORTS]]
    def ext_open(m):
        n = type_name(type_tree(m)[0] if type_tree(m).kind == 'Type' else type_tree(m)); return n
    guard = f'@available({availability}, *)'
    for m in sorted(all_members, key=lambda m: (m not in public_types, m)):
        if m in public_types:
            groups = collections.OrderedDict()
            for w, o, d in all_members[m]: groups.setdefault((w, o == ''), []).append(d)
        else:
            body = bodies.get(m)
            if not body: continue
            mod, p = nominal_path(type_tree(m))
            if len(p) > 1:
                k = path_key(mod, p[:-1]); q = public_paths.get(k) or by_path.get(k)
                try: ext_open(q)
                except Unsupported: excluded.add(m); continue
                out += [(m, guard)] + [(m, MOVED)] * (q in public_types) + [(m, f'extension {ext_open(q)} {{')] + [(k, '  ' + l) for k, l in body] + [(m, '}')]
            else: out += [(m, guard)] + body
            groups = collections.OrderedDict()
            for w, o, d in all_members[m]:
                if w or o: groups.setdefault((w, o == 'E' and not w), []).append(d)
        if groups:
            try: n = ext_open(m)
            except Unsupported: continue
            for (w, moved), ds in groups.items():
                key = f'extension {m}{w}{moved}'
                if key in excluded: continue
                out += [(key, guard)] + [(key, MOVED)] * (moved and not w) + [(key, f'extension {n}{w} {{')] + [(d.key, '  ' + d.text) for d in ds] + [(key, '}')]
        if m not in public_types:
            for s, c, sig in conformances.get(m, []):
                if s in excluded or s not in linkable: continue
                try:
                    pn = c[1]
                    while pn.kind == 'Type': pn = pn[0]
                    pk = path_key(*nominal_path(pn))
                    if pk in NO_CONFORMANCE: continue
                    params, _ = generic_params(m); scope = Scope(params)
                    rq = signature(sig, scope, -1)[1] if sig else []
                    out += [(s, guard), (s, f'extension {ext_open(m)} : {type_name(pn)}{where(rq)} {{}}')]
                except (Unsupported, IndexError): skipped['conformance'] += 1
    return out

forced = set(); bad = set(); renamed = {}; modifier = {}
def assoc_lines(m):
    out = []
    params, _ = generic_params(m); scope = Scope(params)
    for n, t in {**assoc.get(m, {})}.items():
        if n == 'Body' and any(re.search(r'(func makeBody|func body|var body)\b.*some ', d.text) for _, _, d in all_members.get(m, [])): continue
        try: by_value(type_tree(t), scope, True); out.append((f'{m}.{n}', f'  public typealias {n} = {ty(type_tree(t), scope)}'))
        except (Unsupported, IndexError): pass
    return out

def plain_names(symbols):
    out = subprocess.run(['xcrun', 'swift-demangle', '-compact'], input='\n'.join(symbols) + '\n', capture_output=True, text=True).stdout.split('\n')
    return {s: re.sub(r'\(extension in SwiftUI\):', '', d).replace('__allocating_init', 'init') for s, d in zip(symbols, out)}

def main():
    global forced
    test = os.path.join(CACHE, 'try'); os.makedirs(test, exist_ok=True)
    path = os.path.join(test, MODULE + '.swiftinterface')
    tried = set()
    for round_ in range(40):
        bodies = generate()
        while bad - excluded:   # Types that could not be printed take their uses with them
            excluded.update(bad); bodies = generate()
        for m, b in bodies.items():
            if b:
                extra = [x for x in assoc_lines(m) if x[0] not in excluded and not any(re.search(r'(struct|enum|class|typealias) ' + x[0].rsplit('.', 1)[1] + r'\b', l) for _, l in b)]
                b[1:1] = extra
        lines = render(bodies)
        open(path, 'w').write('\n'.join(l for _, l in lines) + '\n')
        r = subprocess.run(['xcrun', 'swift-frontend', '-compile-module-from-interface', path, '-o', os.path.join(test, MODULE + '.swiftmodule'), '-module-name', MODULE, '-module-abi-name', 'SwiftUI', '-enable-library-evolution', '-swift-version', '5', '-enable-objc-interop', '-sdk', sdk, '-target', target, '-module-cache-path', CACHE, '-diagnostic-style', 'llvm'], capture_output=True, text=True)
        errors = re.findall(re.escape(MODULE + '.swiftinterface') + r':(\d+):\d+: error: (.*)', r.stderr)
        fixed = set(); progress = False
        for n, e in errors:
            k = lines[int(n) - 1][0]; x = re.match(r"'(\w+)' has been renamed to '([\w.]+)'", e)
            if x and x[1] not in renamed: renamed[x[1]] = x[2]; progress = True
            if x and renamed.get(x[1]) == x[2] and x[1] not in tried: fixed.add(k)
            want = 'override' if "requires an 'override' keyword" in e else 'convenience' if 'did you mean this to be a convenience initializer' in e else None
            if want and k not in modifier: modifier[k] = want; fixed.add(k); progress = True
        tried.update(renamed)
        new = {lines[int(n) - 1][0] for n, _ in errors} - excluded - fixed - {''}
        if not errors:
            if r.returncode:   # The compiler gives up on a function that SwiftUI's own modules have the body of, declared in another way
                clash = re.search(r"SILFunction type mismatch for '([^']+)'", r.stderr)
                keys = {k for k, ss in decl_symbols.items() if clash and clash[1] in ss} - excluded
                if not keys: sys.exit(r.stderr[:3000])
                excluded.update(keys); continue
            have = set()
            for n in walk(digest(MODULE, '-I', test)):
                x = n.get('mangledName')
                if x: have |= {x, x[:-2] + 'fC'} if x.endswith('fc') else {x}
            mine = {k: ss for k, ss in decl_symbols.items() if k in {k for k, _ in lines}}
            plain = plain_names(list(have) + [s for ss in mine.values() for s in ss])
            same = {plain[x] for x in have}
            differ = {k for k, ss in mine.items() if k not in forced and any(s not in have for s in ss)}
            force = {k for k in differ if all(plain[s] in same for s in mine[k])}
            keys = (differ - force) | {k for k in forced & set(mine) if any(plain[s] not in same for s in mine[k])}
            keys |= {m for m in bodies if bodies[m] and '$s' + m not in have}
            forced |= force
            keys -= excluded
            if not keys and not force: break
            if not keys: continue
            new = keys
        if not new and not progress: sys.exit('stuck:\n' + r.stderr[:3000])
        excluded.update(new)
    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    text = '\n'.join(l for _, l in lines) + '\n'
    with open(output, 'w') as f: f.write(text.replace(target, target.replace(version, lowest), 1))
    hidden = [m for m in types if m not in public_types]
    count = len({k for k, _ in lines} & set(decl_symbols))
    print(f'{platform}: {sum(1 for m in bodies if bodies[m])} of {len(hidden)} hidden types and {count} members')

main()
