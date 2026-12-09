import unittest

try:
    from odoo import Command
    from odoo.exceptions import UserError
    from odoo.tests import TransactionCase, tagged
except ModuleNotFoundError as error:
    if error.name != "odoo":
        raise
    raise unittest.SkipTest("Requires an Odoo test database") from error


@tagged("post_install", "-at_install")
class TestCapacityReprocessReceipt(TransactionCase):
    def _make_order(self, tracking):
        kg = self.env.ref("uom.product_uom_kgm")
        center = self.env["mrp.workcenter"].create({"name": "Reproceso de prueba"})
        plan = self.env["debytex.mrp.center.capacity.plan"].create({
            "workcenter_id": center.id,
            "state": "closed",
        })
        product = self.env["product.template"].create({
            "name": "Material recuperado de prueba",
            "type": "consu",
            "is_storable": True,
            "tracking": tracking,
            "uom_id": kg.id,
            "uom_po_id": kg.id,
        }).product_variant_id
        product.is_reproceso = True
        order = self.env["mrp.production"].create({
            "product_id": product.id,
            "product_qty": 3.60,
            "product_uom_id": kg.id,
            "capacity_reprocess_plan_id": plan.id,
            "capacity_reprocess_result_ids": [Command.create({
                "result_type": "free",
                "width_cm": 30,
                "roll_quantity": 1,
                "meters_per_roll": 1000,
                "grammage_g_m2": 12,
                "estimated_weight_kg": 3.60,
            })],
        })
        plan.reprocess_production_id = order
        return order

    def test_receives_actual_weight_once_without_components(self):
        order = self._make_order("none")
        action = order.action_open_capacity_reprocess_receipt()
        receipt = self.env[action["res_model"]].with_context(action["context"]).create({
            "weight_kg": 3.25,
        })
        receipt.action_receive()

        self.assertEqual(order.state, "done")
        self.assertAlmostEqual(order.capacity_reprocess_result_ids.estimated_weight_kg, 3.60)
        self.assertFalse(order.move_raw_ids)
        self.assertFalse(order.rollo_ids)
        self.assertEqual(len(order.move_finished_ids), 1)
        self.assertEqual(order.move_finished_ids.state, "done")
        self.assertAlmostEqual(order.qty_produced, 3.25)
        with self.assertRaises(UserError):
            receipt.action_receive()
        quant = self.env["stock.quant"]._get_available_quantity(
            order.product_id, order.location_dest_id, strict=True,
        )
        self.assertAlmostEqual(quant, 3.25)

    def test_requires_lot_and_records_it_on_finished_move(self):
        order = self._make_order("lot")
        receipt = self.env["debytex.mrp.capacity.reprocess.receipt"].create({
            "production_id": order.id,
            "weight_kg": 3.60,
        })
        with self.assertRaises(UserError), self.env.cr.savepoint():
            receipt.action_receive()
        self.assertEqual(order.state, "draft")

        receipt.lot_name = "REPROCESO-TEST"
        receipt.action_receive()
        self.assertEqual(order.state, "done")
        self.assertEqual(order.lot_producing_id.name, "REPROCESO-TEST")
        self.assertEqual(order.move_finished_ids.move_line_ids.lot_id, order.lot_producing_id)
