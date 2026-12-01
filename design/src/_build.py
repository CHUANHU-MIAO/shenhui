import io, os, re, sys

base = os.path.dirname(os.path.abspath(__file__))
outdir = os.path.dirname(base)
def rd(n):
    with io.open(os.path.join(base, n), encoding='utf-8') as f:
        return f.read()

p1 = rd('_p1.html')
css = rd('_p2.css') + '\n' + rd('_p8-theme-navy.css')
assert '</style>' in p1
p1 = p1.replace('</style>', css + '\n</style>')

js = ''.join(rd(n) for n in ['_p2.js', '_p3.js', '_p4.js', '_p5.js', '_p6.js', '_p7.js'])
assert '</script>' not in js, 'js contains closing script tag'

out = p1 + js + '\n</script>\n</body>\n</html>\n'
with io.open(os.path.join(outdir, 'ui-v3.html'), 'w', encoding='utf-8') as f:
    f.write(out)

lines = out.count('\n') + 1
print('written ui-v3.html  lines=%d  bytes=%d' % (lines, len(out.encode('utf-8'))))
print('pages defined:', len(re.findall(r"^def\('", js, re.M)))
