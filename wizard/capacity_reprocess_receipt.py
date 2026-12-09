from odoo import api, fields, models


class MrpCapacityReprocessReceipt(models.TransientModel):
    _name = "debytex.mrp.capacity.reprocess.receipt"
    _description = "Entrada a almacén de reproceso por capacidad"

    production_id = fields.Many2one(
        "mrp.production", string="Orden de reproceso", required=True, readonly=True
    )
    product_id = fields.Many2one(related="production_id.product_id")
    location_dest_id = fields.Many2one(
        related="production_id.location_dest_id", string="Destino"
    )
    estimated_weight_kg = fields.Float(
        string="Peso estimado (kg)", compute="_compute_estimated_weight", digits=(16, 3)
    )
    product_tracking = fields.Selection(related="production_id.product_tracking")
    weight_kg = fields.Float(
        string="Peso real (kg)", required=True, digits="Product Unit of Measure"
    )
    lot_name = fields.Char(string="Lote")

    @api.depends("production_id.capacity_reprocess_result_ids.estimated_weight_kg")
    def _compute_estimated_weight(self):
        for receipt in self:
            receipt.estimated_weight_kg = sum(
                receipt.production_id.capacity_reprocess_result_ids.mapped(
                    "estimated_weight_kg"
                )
            )

    def action_receive(self):
        self.ensure_one()
        self.check_access("read")
        self.production_id._receive_capacity_reprocess(self.weight_kg, self.lot_name)
        return {"type": "ir.actions.client", "tag": "reload"}
