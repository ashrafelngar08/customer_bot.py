import json
import requests

BASE = "https://xprostore.store/api/v1"
KEY = input("API key: ").strip()
H = {"Authorization": "Bearer " + KEY, "Accept": "application/json"}


def call(params=None):
    r = requests.get(BASE + "/services", headers=H, params=params, timeout=30)
    return r


def items_of(body):
    if isinstance(body, dict):
        return body.get("data") or body.get("services") or []
    return body if isinstance(body, list) else []


def ids_of(items):
    out = []
    for s in items:
        try:
            out.append(int(s.get("id")))
        except (TypeError, ValueError):
            pass
    return out


r = call()
if r.status_code != 200:
    raise SystemExit("❌ الـ API key غلط أو مش شغال (status %s)" % r.status_code)
body = r.json()

print("=== الطلب الأول (من غير أي باراميتر) ===")
print("type:", type(body).__name__)
if isinstance(body, dict):
    print("مفاتيح الرد:", list(body.keys()))
    for k, v in body.items():
        if isinstance(v, list):
            print(" %s: قائمة فيها %d عنصر" % (k, len(v)))
        else:
            print(" %s: %s" % (k, json.dumps(v, ensure_ascii=False)[:220]))
first_items = items_of(body)
first_ids = ids_of(first_items)
print("عدد الخدمات:", len(first_items), "| أصغر id:", min(first_ids or [0]), "| أكبر id:", max(first_ids or [0]))
print("\nهيدرز مهمة:")
for k, v in r.headers.items():
    if any(w in k.lower() for w in ("total", "page", "link", "limit", "remaining", "count", "cursor")):
        print(" ", k, "=", v[:150])

all_ids = set(first_ids)
print("\n=== تجارب الباراميترات (كام خدمة رجعت / كام جديد عن اللي فات) ===")
tests = [{"page": 1}, {"page": 2}, {"page": 3}, {"limit": 100}, {"limit": 500}, {"per_page": 100},
         {"per_page": 500}, {"offset": 50}, {"offset": 100}, {"page": 2, "per_page": 50}, {"page": 2, "limit": 50}]
for p in tests:
    try:
        rr = call(p)
    except Exception as e:
        print(p, "-> خطأ شبكة", e)
        continue
    if rr.status_code != 200:
        print("%-28s -> status %s" % (p, rr.status_code))
        continue
    its = items_of(rr.json())
    ids = ids_of(its)
    new = [i for i in ids if i not in all_ids]
    all_ids.update(ids)
    print("%-28s -> %3d خدمة | جديد: %3d | ids %s..%s" % (p, len(its), len(new), min(ids or [0]), max(ids or [0])))

print("\nإجمالي الخدمات المختلفة اللي اتجمعت:", len(all_ids))
print("خلص. ابعتلي الناتج كله (احذف سطر الـ API key).")
