from cache import Cache
from quota import Quota


class PriceService:
    def __init__(self, db):
        self.db = db
        self.cache = Cache()
        self.quota = Quota(limit=100)

    def get_price(self, sku):
        return self.cache.get_or_load(sku, self.db.load_price)

    def set_price(self, user_id, sku, price):
        if not self.quota.try_take(user_id):
            raise PermissionError("quota exhausted")
        self.db.save_price(sku, price)
        self.cache.invalidate(sku)
