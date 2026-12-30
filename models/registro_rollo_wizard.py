from math import isfinite

from odoo import _, fields, models
from odoo.exceptions import UserError


class RegistroRolloWizard(models.TransientModel):
    _inherit = "registro.rollo.wizard"

    # Compatibility for a legacy/custom database view that still references
    # this field even though it is absent from the current custom_novici code.
    page_index = fields.Integer(string="Página activa", default=0)
    capacity_plan_line_id = fields.Many2one(
        "debytex.mrp.center.capacity.plan.line", string="Línea del plan", readonly=True,
    )
    roll_product_id = fields.Many2one(related="production_id.product_id", string="Producto")

    def action_registrar_rollo(self):
        self.ensure_one()
        production = self.production_id
        if not production.fecha_inicio_turno or production.state in ("done", "cancel"):
            raise UserError(_("El turno de %s debe estar activo para registrar rollos.") % production.display_name)
        if not isfinite(self.peso_rollo):
            raise UserError(_("Indique un peso válido para el rollo."))
        line = self.capacity_plan_line_id
        if not line:
            return super().action_registrar_rollo()

        line.plan_id._lock_capacity_plan()
        if not line.can_operate_shift or production != line.execution_production_id:
            raise UserError(_("Vuelva a abrir Registrar rollo desde la fila de la orden en el turno activo."))
        action = super().action_registrar_rollo()
        action["name"] = _("Registrar rollo - %s") % production.display_name
        action["context"]["default_capacity_plan_line_id"] = line.id
        return action
