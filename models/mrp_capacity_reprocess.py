from collections import defaultdict
from math import isfinite

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_is_zero, float_round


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
    capacity_reprocess_roll_count = fields.Float(
        string="Rollos de refile fijo",
        compute="_compute_capacity_reprocess_totals",
        digits="Product Unit of Measure",
    )
    capacity_reprocess_weight_kg = fields.Float(
        string="Peso de reproceso (kg)",
        compute="_compute_capacity_reprocess_totals",
        digits=(16, 3),
    )
    capacity_reprocess_consumption_ids = fields.One2many(
        related="capacity_reprocess_plan_id.reprocess_consumption_ids",
        string="Consumo asignado al reproceso",
        readonly=True,
    )

    @api.depends(
        "capacity_reprocess_result_ids.result_type",
        "capacity_reprocess_result_ids.roll_quantity",
        "product_qty", "qty_produced", "state",
    )
    def _compute_capacity_reprocess_totals(self):
        for order in self:
            edges = order.capacity_reprocess_result_ids.filtered(
                lambda result: result.result_type in ("fixed_left", "fixed_right")
            )
            order.capacity_reprocess_roll_count = sum(edges.mapped("roll_quantity"))
            order.capacity_reprocess_weight_kg = (
                order.qty_produced if order.state == "done" else order.product_qty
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
            or self.workorder_ids.filtered(lambda workorder: workorder.state != "cancel")
        ):
            raise UserError(
                _("La orden de reproceso debe estar sin turno ni operaciones activas.")
            )
        if self.move_raw_ids.filtered(
            lambda move: move.state != "cancel"
            and (not move.capacity_reprocess_component or move.state == "done")
        ):
            raise UserError(_("Revise los componentes ya preparados de esta orden de reproceso."))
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

    def _prepare_capacity_reprocess_components(self):
        self.ensure_one()
        entries = self.capacity_reprocess_consumption_ids
        grouped = defaultdict(float)
        for entry in entries:
            key = (entry.product_id, entry.product_uom_id, entry.location_id)
            grouped[key] += entry.quantity
        active_moves = self.move_raw_ids.filtered(lambda move: move.state != "cancel")
        if not active_moves:
            for (product, uom, location), quantity in grouped.items():
                values = self._get_move_raw_values(product, quantity, uom)
                values.update({
                    "name": product.display_name,
                    "location_id": location.id,
                    "warehouse_id": location.warehouse_id.id,
                    "consumo_real": quantity,
                    "capacity_reprocess_component": True,
                })
                active_moves |= self.env["stock.move"].create(values)
        recorded = {
            (move.product_id, move.product_uom, move.location_id): move.consumo_real
            for move in active_moves
        }
        if len(recorded) != len(active_moves) or recorded.keys() != grouped.keys() or any(
            float_compare(recorded[key], qty, precision_rounding=key[1].rounding)
            for key, qty in grouped.items()
        ):
            raise UserError(_("Los componentes no coinciden con el consumo asignado al reproceso."))
        return active_moves

    def _post_capacity_reprocess_components(self, moves):
        self.ensure_one()
        needed = defaultdict(float)
        reservations = defaultdict(float)
        for move in moves:
            key = (move.product_id, move.location_id)
            uom = move.product_id.uom_id
            needed[key] += move.product_uom._compute_quantity(
                move.consumo_real, uom, round=False,
            )
            reservations[key] += sum(
                line.product_uom_id._compute_quantity(line.quantity, uom, round=False)
                for line in move.move_line_ids
            )
        for (product, location), quantity in needed.items():
            if not product.is_storable:
                continue
            quants = self.env["stock.quant"].sudo().search([
                ("product_id", "=", product.id),
                ("location_id", "child_of", location.id),
                ("company_id", "in", [False, self.company_id.id]),
            ])
            available = (
                sum(quants.mapped("quantity")) - sum(quants.mapped("reserved_quantity"))
                + reservations[product, location]
            )
            if float_compare(quantity, available, precision_rounding=product.uom_id.rounding) > 0:
                raise UserError(
                    _("Existencias insuficientes de %(product)s en %(location)s para el reproceso.")
                    % {"product": product.display_name, "location": location.display_name}
                )
        for move in moves:
            move._set_quantity_done(move.consumo_real)
            if move.has_tracking != "none" and move.move_line_ids.filtered(
                lambda line: not line.lot_id and not line.lot_name
                and not float_is_zero(line.quantity, precision_rounding=line.product_uom_id.rounding)
            ):
                raise UserError(
                    _("Falta el lote de %s para registrar su consumo en el reproceso.")
                    % move.product_id.display_name
                )
            move.picked = True

    def _receive_capacity_reprocess(self, weight_kg, lot_name):
        self.ensure_one()
        self.check_access("write")
        self.flush_recordset(["state"])
        # Serialize confirmations of the same order before posting any stock.
        self.env.cr.execute(
            "SELECT id FROM mrp_production WHERE id = %s FOR UPDATE", (self.id,)
        )
        self.invalidate_recordset(["state", "move_raw_ids", "move_finished_ids"])
        self._check_capacity_reprocess_receipt()
        self = self.with_company(self.company_id)
        self._check_company()

        rounding = self.product_uom_id.rounding
        if not isfinite(weight_kg) or float_compare(
            weight_kg, 0, precision_rounding=rounding
        ) <= 0:
            raise UserError(_("Indique un peso real mayor que cero en kilogramos."))
        weight_kg = float_round(weight_kg, precision_rounding=rounding)

        raw_moves = self._prepare_capacity_reprocess_components()
        if self.state == "draft":
            self.action_confirm()
        draft_moves = raw_moves.filtered(lambda move: move.state == "draft")
        if draft_moves:
            draft_moves._action_confirm(merge=False)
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
        self._post_capacity_reprocess_components(raw_moves)

        output_order = self.with_context(no_procurement=True)
        output_order._post_inventory(cancel_backorder=True)
        if (
            output.state != "done"
            or float_compare(output.quantity, weight_kg, precision_rounding=rounding) != 0
            or (lot and output.move_line_ids.lot_id != lot)
        ):
            raise UserError(_("No se pudo verificar la entrada del reproceso en inventario."))
        if raw_moves.filtered(
            lambda move: move.state != "done" or float_compare(
                move.quantity, move.consumo_real, precision_rounding=move.product_uom.rounding,
            )
        ):
            raise UserError(_("El consumo del reproceso no coincide con el asignado en el plan."))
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


class StockMove(models.Model):
    _inherit = "stock.move"

    capacity_reprocess_component = fields.Boolean(copy=False, readonly=True)


class StockMoveLine(models.Model):
    _inherit = "stock.move.line"

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get("line_report_capacity_completion_plan_id"):
            vals_list = [self._capacity_stock_line_quantity(vals) for vals in vals_list]
        return super().create(vals_list)

    def write(self, vals):
        if self.env.context.get("line_report_capacity_completion_plan_id"):
            vals = self._capacity_stock_line_quantity(vals)
        return super().write(vals)

    @staticmethod
    def _capacity_stock_line_quantity(vals):
        # custom_novici still supplies qty_done when closing manufacturing orders.
        values = dict(vals)
        if "qty_done" in values:
            values.setdefault("quantity", values.pop("qty_done"))
        return values


class MrpCenterCapacityReprocessConsumption(models.Model):
    _name = "debytex.mrp.center.capacity.reprocess.consumption"
    _description = "Consumo general asignado al reproceso"
    _check_company_auto = True

    plan_id = fields.Many2one(
        "debytex.mrp.center.capacity.plan", required=True, index=True, ondelete="cascade",
    )
    company_id = fields.Many2one(related="plan_id.company_id", store=True, index=True)
    product_id = fields.Many2one(
        "product.product", string="Material", required=True, check_company=True,
    )
    product_uom_id = fields.Many2one("uom.uom", string="Unidad", required=True)
    location_id = fields.Many2one(
        "stock.location", string="Desde", required=True, check_company=True,
    )
    quantity = fields.Float(string="Consumo asignado", required=True, digits="Product Unit of Measure")

    @api.model_create_multi
    def create(self, vals_list):
        entries = super().create(vals_list)
        entries.plan_id.check_access("write")
        for entry in entries:
            if entry.plan_id.state != "started" or entry.plan_id.reprocess_production_id:
                raise UserError(_("Capture el consumo de reproceso durante el turno del plan."))
            if (
                entry.location_id.usage != "internal"
                or not isfinite(entry.quantity) or entry.quantity <= 0
                or entry.product_uom_id.category_id != entry.product_id.uom_id.category_id
            ):
                raise ValidationError(_("Revise la ubicación, cantidad y unidad del consumo de reproceso."))
        return entries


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
