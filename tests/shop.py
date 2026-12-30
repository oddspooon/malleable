"""A small made-up shop that most tests start from. No model call and no network."""
import functools
import os
import shutil
import tempfile
import unittest

from malleable import SpecError, Store

A, B, C = "a-1", "a-2", "b-1"
SCHEMA = {
    "key": {"name": "sku", "definition": "item number"},
    "dimensions": {"brand": "who makes it", "shelf": "front or back", "category": "kind of item"},
    "columns": {
        "price": {"kind": "money", "definition": "one-time price of the item, US dollars", "synonyms": ["cost"]},
        "discount": {"kind": "amount off", "definition": "largest amount off"},
        "code": {"kind": "text", "definition": "coupon code, recorded in capitals (SAVE-20)", "synonyms": ["coupon code"]},
        "member_percent": {"kind": "percent", "definition": "percent off for members"},
        "members_only": {"kind": "yes/no", "definition": "whether only members can buy it"},
        "stock_days": {"kind": "days", "definition": "days until it is back in stock"}},
    "rules": ["coupon-case"]}
ROWS = [
    {"sku": A, "day": "2026-12-25", "brand": "a", "shelf": "front", "discount": "20%", "members_only": "yes"},
    {"sku": A, "day": "2026-12-28", "brand": "a", "shelf": "front", "discount": "$41", "members_only": "no", "member_percent": "30%"},
    {"sku": B, "day": "2026-12-25", "brand": "a", "shelf": "back", "category": "lamp", "price": "50", "members_only": "yes"},
    {"sku": B, "day": "2026-12-28", "brand": "a", "shelf": "back", "category": "lamp", "price": "40.5", "quote:price": "q", "discount": "25%", "code": "O'NEIL"},
    {"sku": C, "day": "2026-12-28", "brand": "b", "shelf": "back", "category": "mug", "price": "60", "quote:price": "q"}]
BUILT = tempfile.TemporaryDirectory()


@functools.cache
def built() -> str:
    """The shop, built once. Tests work on copies."""
    path = os.path.join(BUILT.name, "shop.duckdb")
    with Store.init(path, SCHEMA, author="tester") as store:
        store.load(ROWS)
    return path


class Shop(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path, self.n = os.path.join(folder.name, "shop.duckdb"), 0
        shutil.copyfile(built(), self.path)
        self.store = Store(self.path, author="tester")
        self.addCleanup(lambda: self.store.close())

    def reopen(self, model=None):
        self.store.close()
        self.store = Store(self.path, model, author="tester")

    def create(self, name, request, spec, **options):
        return self.store.create_view(name, spec, request, **options)

    def edit(self, name, request, spec):
        return self.store.edit_view(name, spec, request)

    def rows(self, **spec):
        self.n += 1
        return self.store.rows(self.create(f"t{self.n}", "r", spec).name)[1]

    def refused(self, message, **spec):
        with self.assertRaisesRegex(SpecError, message):
            self.rows(**spec)
