import unittest

try:
    from odoo import Command, fields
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

    def test_consumes_only_the_assigned_reprocess_materials_when_received(self):
        order = self._make_order("none")
        qty = 4.25
        resin = self.env["product.template"].create({
            "name": "Resina de prueba",
            "type": "consu",
            "is_storable": True,
            "uom_id": order.product_uom_id.id,
            "uom_po_id": order.product_uom_id.id,
        }).product_variant_id
        available = 10.0
        self.env["stock.quant"]._update_available_quantity(resin, order.location_src_id, available)
        plan = order.capacity_reprocess_plan_id
        plan.write({"state": "started", "reprocess_production_id": False})
        self.env["debytex.mrp.center.capacity.reprocess.consumption"].create({
            "plan_id": plan.id,
            "product_id": resin.id,
            "product_uom_id": resin.uom_id.id,
            "location_id": order.location_src_id.id,
            "quantity": qty,
        })
        plan.write({"state": "closed", "reprocess_production_id": order.id})
        components = order._prepare_capacity_reprocess_components()
        self.assertEqual(components.state, "draft")
        self.assertAlmostEqual(components.consumo_real, qty)
        self.assertEqual(order._prepare_capacity_reprocess_components(), components)

        order._receive_capacity_reprocess(3.60, False)
        self.assertEqual(components.state, "done")
        self.assertAlmostEqual(components.quantity, qty)
        self.assertAlmostEqual(order.qty_produced, 3.60)
        self.assertAlmostEqual(
            self.env["stock.quant"]._get_available_quantity(resin, order.location_src_id, strict=True),
            available - qty,
        )

    def test_roll_wizard_preserves_the_order_when_reopened(self):
        first, second = self._make_order("none"), self._make_order("none")
        plan = first.capacity_reprocess_plan_id
        started_at = fields.Datetime.now()
        plan.state = "started"
        lines = self.env["debytex.mrp.center.capacity.plan.line"]
        for order in (first, second):
            order.action_confirm()
            order.fecha_inicio_turno = started_at
            lines |= lines.create({
                "plan_id": plan.id,
                "production_id": order.id,
                "execution_production_id": order.id,
                "width_cm": 10,
            })
        action = lines[1].action_register_roll()
        wizard = self.env[action["res_model"]].with_context(action["context"]).create({
            "peso_rollo": 4.8,
        })
        next_action = wizard.action_registrar_rollo()
        self.assertEqual(next_action["context"]["default_production_id"], second.id)
        self.assertEqual(next_action["context"]["default_capacity_plan_line_id"], lines[1].id)
        self.assertTrue(second.rollo_ids)
        self.assertFalse(first.rollo_ids)

        wrong_order = wizard.copy({"production_id": first.id})
        with self.assertRaises(UserError):
            wrong_order.action_registrar_rollo()

    def test_send_to_stock_leaves_the_order_without_rolls_and_keeps_a_backorder(self):
        first, second = self._make_order("none"), self._make_order("none")
        plan = first.capacity_reprocess_plan_id
        lines = self.env["debytex.mrp.center.capacity.plan.line"]
        for order in (first, second):
            order.write({"capacity_reprocess_plan_id": False, "product_qty": 5})
            order.action_confirm()
            lines |= lines.create({
                "plan_id": plan.id,
                "production_id": order.id,
                "execution_production_id": order.id,
                "width_cm": 10,
            })

        resin = self.env["product.template"].create({
            "name": "Componente de rollos de prueba",
            "type": "consu",
        }).product_variant_id
        move = self.env["stock.move"].create(first._get_move_raw_values(resin, 5, resin.uom_id))
        move._action_confirm(merge=False)
        move.consumo_real = 2
        for _ in range(2):
            self.env["produccion.rollo.line"].create({
                "production_id": first.id,
                "peso_rollo": 1.25,
            })

        self.assertEqual(plan._capacity_productions_to_send(), first)
        plan.action_send_all_to_stock()
        self.assertEqual(first.state, "done")
        self.assertEqual(first.qty_produced, 2)
        self.assertEqual(move.state, "done")
        self.assertEqual(move.quantity, 2)
        self.assertIn(second.state, ("confirmed", "progress"))
        remainder = lines[0].remainder_production_id
        self.assertTrue(remainder)
        self.assertEqual(remainder.product_qty, 3)
        self.assertIn(resin, remainder.move_raw_ids.product_id)
