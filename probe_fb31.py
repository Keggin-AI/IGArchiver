"""Probe 31: find the link-attachment payload in a permalink HTML page."""
import sys, re, json
sys.path.insert(0, '.')
from archivr.fb import FbGuest

g = FbGuest()
r = g._s.get('https://www.facebook.com/pslatlanta/posts/654082706908053', timeout=30)
h = r.text
print('status', r.status_code, 'len', len(h))

# escape-free searches on the raw HTML
for key in ('"link_url"', '"styling"', '"share_title"', '"title_with_entities"',
            '"description"', '"action_links"', '"canonical_uri"',
            'external_url', '"media_title"'):
    idxs = [m.start() for m in re.finditer(re.escape(key), h)]
    print(f"{key}: {len(idxs)} hits")
    if idxs:
        i = idxs[0]
        print("   ctx:", h[i:i+260].replace('\\n', ' ')[:260])

print()
# the story attachment block: find the story by id and print its attachments region
sid_key = '"attachments":'
idxs = [m.start() for m in re.finditer(re.escape(sid_key), h)]
print('"attachments":', len(idxs), 'hits')
for i in idxs[:3]:
    seg = h[i:i+1200]
    print('---'); print(seg[:1200])
