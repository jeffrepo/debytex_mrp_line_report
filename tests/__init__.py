from . import test_calculations
from . import test_capacity

try:
    import odoo
except ModuleNotFoundError:
    pass
else:
    from . import test_capacity_reprocess_receipt
