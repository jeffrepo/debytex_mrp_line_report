from math import isfinite

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_round


REPROCESS_RESULT_TYPES = [
    ("fixed_left", "Refile fijo izquierdo"),
    ("fixed_right", "Refile fijo derecho"),
    ("free", "Ancho útil sobrante"),
]


class ProductTemplate(models.Model):
    _inherit = "product.template"

    capacity_reprocess_signature = fields.Char(
        string="Clave de reproceso por capacidad",
        readonly=True,
        copy=False,
        index=True,
    )


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    capacity_reprocess_plan_id = fields.Many2one(
        "debytex.mrp.center.capacity.plan",
        string="Plan de capacidad de origen",
        readonly=True,
        copy=False,
        index=True,
        ondelete="set null",
    )
    capacity_reprocess_result_ids = fields.One2many(
        "debytex.mrp.center.capacity.reprocess.result",
        "production_id",
        string="Resultados de reproceso",
        readonly=True,
        copy=False,
    )

    def action_open_capacity_reprocess_receipt(self):
        self.ensure_one()
        self._check_capacity_reprocess_receipt()
        return {
            "type": "ir.actions.act_window",
            "name": _("Enviar reproceso a almacén"),
            "res_model": "debytex.mrp.capacity.reprocess.receipt",
            "views": [(
                self.env.ref(
                    "debytex_mrp_line_report.view_capacity_reprocess_receipt_form"
                ).id,
                "form",
            )],
            "target": "new",
            "context": {
                **self.env.context,
                "default_production_id": self.id,
                "default_weight_kg": self.product_qty,
                "default_lot_name": self.lot_producing_id.name or self.name,
            },
        }

    def _check_capacity_reprocess_receipt(self):
        self.ensure_one()
        self.check_access("write")
        plan = self.capacity_reprocess_plan_id
        if (
            not plan
            or plan.reprocess_production_id != self
            or not self.capacity_reprocess_result_ids
            or plan.state != "closed"
        ):
            raise UserError(_("Seleccione la orden de reproceso de un turno finalizado."))
        if self.state in ("done", "cancel") or self.move_finished_ids.filtered(
            lambda move: move.state == "done"
        ):
            raise UserError(_("La orden ya está cerrada o tiene una entrada registrada."))
        if (
            self.fecha_inicio_turno
            or self.move_raw_ids.filtered(lambda move: move.state != "cancel")
            or self.workorder_ids.filtered(lambda workorder: workorder.state != "cancel")
        ):
            raise UserError(
                _("La orden de reproceso debe estar sin turno, operaciones ni componentes activos.")
            )
        kg = self.env.ref("uom.product_uom_kgm")
        if (
            self.company_id != plan.company_id
            or not self.product_id.is_reproceso
            or not self.product_id.is_storable
            or self.product_id.uom_id != kg
            or self.product_uom_id != kg
            or self.location_dest_id.usage != "internal"
        ):
            raise UserError(
                _("Se requiere un producto de reproceso almacenable en kilogramos y un destino interno.")
            )
        if self.product_tracking == "serial":
            raise UserError(
                _("Para recibir kilos de reproceso, configure el producto por lote o sin seguimiento.")
            )

    def _receive_capacity_reprocess(self, weight_kg, lot_name):
        self.ensure_one()
        self.check_access("write")
        self.flush_recordset(["state"])
        # Serialize confirmations of the same order before posting any stock.
        self.env.cr.execute(
            "SELECT id FROM mrp_production WHERE id = %s FOR UPDATE", (self.id,)
        )
        self.invalidate_recordset(["state", "move_finished_ids"])
        self._check_capacity_reprocess_receipt()
        self = self.with_company(self.company_id)
        self._check_company()

        rounding = self.product_uom_id.rounding
        if not isfinite(weight_kg) or float_compare(
            weight_kg, 0, precision_rounding=rounding
        ) <= 0:
            raise UserError(_("Indique un peso real mayor que cero en kilogramos."))
        weight_kg = float_round(weight_kg, precision_rounding=rounding)

        if self.state == "draft":
            self.action_confirm()
        output = self.move_finished_ids.filtered(lambda move: move.state != "cancel")
        if (
            len(output) != 1
            or output.product_id != self.product_id
            or output.product_uom != self.product_uom_id
            or output.location_id.usage != "production"
            or output.location_dest_id != self.location_dest_id
        ):
            raise UserError(
                _("La orden debe tener un único movimiento de producto terminado al destino indicado.")
            )
        if output.picked and output.quantity:
            raise UserError(_("Revise la cantidad preparada en el movimiento de producto terminado."))

        lot = (
            self._find_or_create_capacity_reprocess_lot(lot_name)
            if self.product_tracking == "lot"
            else self.env["stock.lot"]
        )
        self.write({"qty_producing": weight_kg, "lot_producing_id": lot.id})

        output_order = self.with_context(no_procurement=True)
        output_order._post_inventory(cancel_backorder=True)
        if (
            output.state != "done"
            or float_compare(output.quantity, weight_kg, precision_rounding=rounding) != 0
            or (lot and output.move_line_ids.lot_id != lot)
        ):
            raise UserError(_("No se pudo verificar la entrada del reproceso en inventario."))
        self.write(
            {
                "date_finished": fields.Datetime.now(),
                "priority": "0",
                "is_locked": True,
                "state": "done",
            }
        )
        output._trigger_assign()
        self.message_post(
            body=_(
                "Entrada de reproceso desde %(plan)s: %(weight)s kg. Lote: %(lot)s.",
                plan=self.capacity_reprocess_plan_id.display_name,
                weight=weight_kg,
                lot=lot.name or _("No aplica"),
            )
        )

    def _find_or_create_capacity_reprocess_lot(self, lot_name):
        self.ensure_one()
        lot_name = (lot_name or "").strip()
        if not lot_name:
            raise UserError(_("Indique el lote para ingresar este producto de reproceso."))
        lots = self.env["stock.lot"].with_company(self.company_id)
        lot = lots.search(
            [
                ("name", "=", lot_name),
                ("product_id", "=", self.product_id.id),
                ("company_id", "in", [False, self.company_id.id]),
            ],
            limit=1,
        )
        return lot or lots.create(
            {
                "name": lot_name,
                "product_id": self.product_id.id,
                "company_id": self.company_id.id,
            }
        )


class MrpCenterCapacityReprocessResult(models.Model):
    _name = "debytex.mrp.center.capacity.reprocess.result"
    _description = "Resultado de reproceso de capacidad por centro"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    production_id = fields.Many2one(
        "mrp.production",
        string="Orden de reproceso",
        required=True,
        index=True,
        ondelete="cascade",
    )
    plan_id = fields.Many2one(
        related="production_id.capacity_reprocess_plan_id",
        string="Plan de capacidad",
        store=True,
        index=True,
    )
    company_id = fields.Many2one(
        related="production_id.company_id",
        store=True,
        index=True,
    )
    product_id = fields.Many2one(
        related="production_id.product_id",
        string="Producto de reproceso",
        store=True,
    )
    result_type = fields.Selection(
        REPROCESS_RESULT_TYPES,
        string="Origen",
        required=True,
    )
    width_cm = fields.Float(string="Ancho (cm)", required=True)
    roll_quantity = fields.Float(
        string="Rollos",
        required=True,
        digits="Product Unit of Measure",
    )
    meters_per_roll = fields.Float(string="Metros por rollo", required=True)
    grammage_g_m2 = fields.Float(string="Gramaje (g/m²)", required=True)
    estimated_weight_kg = fields.Float(
        string="Peso estimado (kg)", required=True, digits=(16, 3)
    )
