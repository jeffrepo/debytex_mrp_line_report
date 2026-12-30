import re
import unicodedata

import pytz
from markupsafe import escape

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_round

from ..services.capacity import (
    compute_quantity_allocation,
    compute_reprocess_results,
    compute_width_capacity,
    has_required_attribute_values,
    maximum_lanes,
    shaft_runs,
)
from .mrp_production_parameters import LINE_REPORT_PARAMETER_FIELD_MAP


CAPACITY_COLORS = (
    "#4e79a7",
    "#59a14f",
    "#f28e2b",
    "#af7aa1",
    "#76b7b2",
    "#e15759",
)

PLAN_STATES = [
    ("draft", "Borrador"),
    ("started", "Turno iniciado"),
    ("closed", "Turno finalizado"),
]

REQUIRED_ATTRIBUTE_FILTERS = (
    ("weight", "Peso", "custom_novici.product_attribute_weight"),
    ("color", "Color", "custom_novici.product_attribute_color"),
    (
        "meters_per_roll",
        "Metros por rollo",
        "custom_novici.product_attribute_metros_x_rollo",
    ),
)
ATTRIBUTE_FILTER_SELECTION = [
    (key, label) for key, label, _xmlid in REQUIRED_ATTRIBUTE_FILTERS
]


class MrpCenterCapacityPlan(models.Model):
    _name = "debytex.mrp.center.capacity.plan"
    _description = "Propuesta de capacidad por centro"
    _order = "planned_date desc, id desc"

    name = fields.Char(
        string="Propuesta",
        required=True,
        readonly=True,
        copy=False,
        default="/",
    )
    state = fields.Selection(
        PLAN_STATES,
        string="Estado",
        required=True,
        readonly=True,
        copy=False,
        default="draft",
        index=True,
    )
    planned_date = fields.Date(
        string="Fecha",
        required=True,
        default=fields.Date.context_today,
    )
    workcenter_id = fields.Many2one(
        "mrp.workcenter",
        string="Centro de trabajo",
        required=True,
        domain=(
            "[('active', '=', True), '|', ('company_id', '=', False), "
            "('company_id', '=', company_id)]"
        ),
        check_company=True,
        ondelete="restrict",
    )
    responsible_id = fields.Many2one(
        "res.users",
        string="Responsable",
        required=True,
        default=lambda self: self.env.user,
    )
    company_id = fields.Many2one(
        "res.company",
        string="Compañía",
        required=True,
        default=lambda self: self.env.company,
        index=True,
    )
    line_ids = fields.One2many(
        "debytex.mrp.center.capacity.plan.line",
        "plan_id",
        string="Órdenes consideradas",
        copy=True,
    )
    attribute_filter_ids = fields.One2many(
        "debytex.mrp.center.capacity.plan.attribute",
        "plan_id",
        string="Atributos de fabricación",
        copy=True,
        default=lambda self: self._capacity_default_attribute_filters(),
    )
    filters_complete = fields.Boolean(
        string="Atributos completos",
        compute="_compute_allowed_productions",
    )
    allowed_production_ids = fields.Many2many(
        "mrp.production",
        string="Órdenes compatibles",
        compute="_compute_allowed_productions",
    )
    notes = fields.Text(string="Observaciones")
    started_at = fields.Datetime(
        string="Turno iniciado el", readonly=True, copy=False
    )
    started_by_id = fields.Many2one(
        "res.users", string="Turno iniciado por", readonly=True, copy=False
    )
    closed_at = fields.Datetime(
        string="Turno finalizado el", readonly=True, copy=False
    )
    closed_by_id = fields.Many2one(
        "res.users", string="Turno finalizado por", readonly=True, copy=False
    )

    total_width_cm = fields.Float(
        string="Ancho total (cm)", compute="_compute_workcenter_widths"
    )
    useful_width_cm = fields.Float(
        string="Ancho útil (cm)", compute="_compute_workcenter_widths"
    )
    fixed_trim_width_cm = fields.Float(
        string="Refile fijo (cm)", compute="_compute_workcenter_widths"
    )
    occupied_width_cm = fields.Float(
        string="Ancho ocupado (cm)", compute="_compute_capacity"
    )
    free_width_cm = fields.Float(
        string="Ancho disponible (cm)", compute="_compute_capacity"
    )
    excess_width_cm = fields.Float(
        string="Exceso (cm)", compute="_compute_capacity"
    )
    utilization_percentage = fields.Float(
        string="Aprovechamiento (%)", compute="_compute_capacity"
    )
    over_capacity = fields.Boolean(
        string="Excede capacidad", compute="_compute_capacity"
    )
    capacity_state = fields.Selection(
        selection=[
            ("empty", "Sin productos"),
            ("available", "Con espacio disponible"),
            ("full", "Ancho completo"),
            ("over", "Excede el ancho"),
        ],
        string="Resultado",
        compute="_compute_capacity",
    )
    capacity_preview_html = fields.Html(
        string="Distribución del ancho",
        compute="_compute_capacity_preview_html",
        sanitize=False,
    )
    reprocess_roll_quantity = fields.Float(
        string="Rollos estimados de reproceso",
        compute="_compute_reprocess_summary",
        digits="Product Unit of Measure",
    )
    reprocess_total_width_cm = fields.Float(
        string="Ancho total de reproceso (cm)",
        compute="_compute_reprocess_summary",
    )
    reprocess_estimated_weight_kg = fields.Float(
        string="Reproceso estimado (kg)",
        compute="_compute_reprocess_summary",
        digits=(16, 3),
    )
    reprocess_preview_html = fields.Html(
        string="Reproceso estimado",
        compute="_compute_reprocess_preview_html",
        sanitize=False,
    )
    reprocess_production_id = fields.Many2one(
        "mrp.production",
        string="Orden de reproceso",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    reprocess_consumption_ids = fields.One2many(
        "debytex.mrp.center.capacity.reprocess.consumption",
        "plan_id",
        string="Consumo de reproceso",
        copy=False,
        readonly=True,
    )
    can_generate_reprocess = fields.Boolean(
        string="Puede generar reproceso",
        compute="_compute_reprocess_summary",
    )

    @api.model_create_multi
    def create(self, vals_list):
        for values in vals_list:
            if values.get("name", "/") == "/":
                values["name"] = self.env["ir.sequence"].next_by_code(
                    "debytex.mrp.center.capacity.plan"
                ) or _("Nueva propuesta")
        plans = super().create(vals_list)
        plans._ensure_required_attribute_filters()
        return plans

    @api.model
    def _capacity_default_attribute_filters(self):
        commands = []
        for key, _label, xmlid in REQUIRED_ATTRIBUTE_FILTERS:
            attribute = self.env.ref(xmlid, raise_if_not_found=False)
            if attribute:
                commands.append(
                    Command.create(
                        {
                            "attribute_key": key,
                            "attribute_id": attribute.id,
                        }
                    )
                )
        return commands

    def _ensure_required_attribute_filters(self):
        for plan in self:
            existing_keys = set(plan.attribute_filter_ids.mapped("attribute_key"))
            commands = []
            for key, _label, xmlid in REQUIRED_ATTRIBUTE_FILTERS:
                if key in existing_keys:
                    continue
                attribute = self.env.ref(xmlid, raise_if_not_found=False)
                if attribute:
                    commands.append(
                        Command.create(
                            {
                                "attribute_key": key,
                                "attribute_id": attribute.id,
                            }
                        )
                    )
            if commands:
                plan.write({"attribute_filter_ids": commands})

    @api.depends(
        "attribute_filter_ids.attribute_key",
        "attribute_filter_ids.attribute_id",
        "attribute_filter_ids.value_id",
        "company_id",
    )
    def _compute_allowed_productions(self):
        required_keys = {
            key for key, _label, _xmlid in REQUIRED_ATTRIBUTE_FILTERS
        }
        for plan in self:
            selected = plan.attribute_filter_ids.filtered(
                lambda item: item.attribute_key in required_keys and item.value_id
            )
            selected_keys = set(selected.mapped("attribute_key"))
            plan.filters_complete = selected_keys == required_keys
            if not plan.filters_complete:
                plan.allowed_production_ids = False
                continue
            domain = [
                ("state", "in", ("confirmed", "progress")),
                ("company_id", "=", plan.company_id.id),
                ("fecha_inicio_turno", "=", False),
            ]
            for value in selected.mapped("value_id"):
                domain.append(
                    (
                        "product_id.product_template_attribute_value_ids."
                        "product_attribute_value_id",
                        "=",
                        value.id,
                    )
                )
            plan.allowed_production_ids = self.env["mrp.production"].search(domain)

    def action_start_shifts(self):
        """Open one shared operation-parameter capture for all proposed orders."""
        self.ensure_one()
        self._validate_capacity_start()
        wizard = self.env[
            "debytex.mrp.center.capacity.start.wizard"
        ].create_from_plan(self)
        return {
            "type": "ir.actions.act_window",
            "name": _("Iniciar turno - %s") % self.display_name,
            "res_model": "debytex.mrp.center.capacity.start.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "view_id": self.env.ref(
                "debytex_mrp_line_report.view_mrp_center_capacity_start_wizard_form"
            ).id,
            "target": "new",
        }

    def _execute_start_shifts(self):
        """Split partial quantities and start every proposed MO atomically."""
        self.ensure_one()
        self._lock_capacity_plan()
        self._validate_capacity_start()

        for line in self.line_ids.sorted(key=lambda item: (item.sequence, item.id)):
            execution, remainder = line._prepare_capacity_execution()
            line._start_capacity_execution(execution, remainder)

        self.write(
            {
                "state": "started",
                "started_at": fields.Datetime.now(),
                "started_by_id": self.env.user.id,
            }
        )
        return {
            "type": "ir.actions.act_window",
            "name": self.display_name,
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_finish_shifts(self):
        """Close every order started by this capacity proposal atomically."""
        self.ensure_one()
        self._lock_capacity_plan()
        if self.state != "started":
            raise UserError(_("Esta propuesta no tiene un turno activo."))

        lines = self.line_ids.sorted(key=lambda item: (item.sequence, item.id))
        if self.reprocess_consumption_ids:
            registered = lines.execution_production_id.rollo_ids.filtered(
                lambda roll: roll.active and not roll.turno_id
            ) | self._capacity_execution_closures().rollo_ids.filtered("active")
            if not registered:
                raise UserError(
                    _("Registre los rollos fabricados antes de finalizar el turno con consumo de reproceso.")
                )

        for line in lines:
            production = line.execution_production_id
            if not production:
                raise UserError(
                    _("La línea de %s no tiene una orden iniciada.")
                    % line.production_id.display_name
                )
            if production.fecha_inicio_turno:
                if not line.can_operate_shift:
                    raise UserError(_("La orden %s tiene otro turno activo.") % production.display_name)
                production.action_cerrar_turno()

        self.write(
            {
                "state": "closed",
                "closed_at": fields.Datetime.now(),
                "closed_by_id": self.env.user.id,
            }
        )
        return {
            "type": "ir.actions.act_window",
            "name": self.display_name,
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def _lock_capacity_plan(self):
        self.ensure_one()
        self.check_access("write")
        self.flush_recordset(["state", "reprocess_production_id"])
        self.env.cr.execute(
            "SELECT id FROM debytex_mrp_center_capacity_plan WHERE id = %s FOR UPDATE",
            (self.id,),
        )
        self.invalidate_recordset(["state", "reprocess_production_id"], flush=False)

    def action_open_reprocess_wizard(self):
        """Review the calculated outputs before creating one reprocess MO."""
        self.ensure_one()
        if self.reprocess_production_id:
            return self.action_open_reprocess_production()
        if self.state != "closed":
            raise UserError(
                _("Finalice el turno antes de generar el reproceso.")
            )
        if not self.reprocess_total_width_cm:
            raise UserError(
                _(
                    "No existe ancho de refile o sobrante para generar "
                    "reproceso."
                )
            )
        if not self.reprocess_roll_quantity:
            raise UserError(
                _("No se encontraron rollos activos en el cierre de este turno.")
            )
        if not self.can_generate_reprocess:
            raise UserError(
                _("Revise el gramaje y los metros por rollo de la propuesta.")
            )
        wizard = self.env[
            "debytex.mrp.center.capacity.reprocess.wizard"
        ].create_from_plan(self)
        return {
            "type": "ir.actions.act_window",
            "name": _("Generar reproceso - %s") % self.display_name,
            "res_model": "debytex.mrp.center.capacity.reprocess.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "view_id": self.env.ref(
                "debytex_mrp_line_report."
                "view_mrp_center_capacity_reprocess_wizard_form"
            ).id,
            "target": "new",
        }

    def action_open_reprocess_production(self):
        self.ensure_one()
        production = self.reprocess_production_id.exists()
        if not production:
            raise UserError(_("Todavía no se ha generado la orden de reproceso."))
        return {
            "type": "ir.actions.act_window",
            "name": production.display_name,
            "res_model": "mrp.production",
            "res_id": production.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_open_material_consumption(self):
        self.ensure_one()
        if self.state != "started":
            raise UserError(_("Sólo puede consumir durante un turno activo."))
        active_lines = self.line_ids.filtered("can_operate_shift")
        if not active_lines:
            raise UserError(_("No hay órdenes con un turno activo."))
        wizard = self.env[
            "debytex.mrp.center.capacity.material.wizard"
        ].create_from_plan(self)
        return {
            "type": "ir.actions.act_window",
            "name": _("Consumir materiales - %s") % self.display_name,
            "res_model": "debytex.mrp.center.capacity.material.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "view_id": self.env.ref(
                "debytex_mrp_line_report."
                "view_mrp_center_capacity_material_wizard_form"
            ).id,
            "target": "new",
        }

    def _capacity_productions(self):
        """Return the order represented by every line, preserving line order."""
        self.ensure_one()
        production_ids = []
        for line in self.line_ids.sorted(
            key=lambda item: (item.sequence, item.id)
        ):
            production = line.execution_production_id or line.production_id
            if production and production.id not in production_ids:
                production_ids.append(production.id)
        return self.env["mrp.production"].browse(production_ids).exists()

    def _capacity_productions_to_send(self):
        self.ensure_one()
        orders = self._capacity_productions().filtered(
            lambda order: order.state in ("confirmed", "progress", "to_close")
            and not order.fecha_inicio_turno
        )
        closures = self._capacity_execution_closures()
        if closures:
            produced = closures.filtered(lambda closure: closure.rollo_ids.filtered("active")).production_id
            return orders & produced
        return orders.filtered(lambda order: order.rollo_ids.filtered("active"))

    def _capacity_related_productions(self):
        """Include partial-order chains used by the existing final outputs."""
        self.ensure_one()
        related = self.env["mrp.production"]
        for production in self._capacity_productions():
            get_related = getattr(production, "_get_all_related_orders", None)
            related |= get_related() if callable(get_related) else production
        return related.exists()

    def _capacity_closed_turns(self):
        self.ensure_one()
        productions = self._capacity_related_productions()
        return self.env["produccion.turno.cierre"].search(
            [("production_id", "in", productions.ids)],
            order="fecha_inicio, id",
        )

    def _capacity_execution_closures(self):
        """Find the closure of this plan for each executed order."""
        self.ensure_one()
        closures = self.env["produccion.turno.cierre"]
        for line in self.line_ids.filtered("execution_production_id"):
            production = line.execution_production_id
            shift = line.shift_history_id
            closure = shift.turn_closure_id
            if not closure and self.started_at:
                domain = [
                    ("production_id", "=", production.id),
                    ("fecha_cierre", ">=", self.started_at),
                    ("fecha_cierre", "<=", self.closed_at or fields.Datetime.now()),
                ]
                if shift.started_at:
                    domain.append(("fecha_inicio", "=", shift.started_at))
                matches = closures.search(domain, limit=2)
                if len(matches) == 1:
                    closure = matches
            if closure and closure.production_id == production:
                closures |= closure
        return closures

    def action_send_all_to_stock(self):
        """Send the outputs of this plan and leave orders without rolls open."""
        self.ensure_one()
        self._lock_capacity_plan()
        if self.state != "closed":
            raise UserError(
                _("Finalice el turno antes de enviar las órdenes a almacén.")
            )
        productions = self._capacity_productions().filtered(
            lambda production: production.state
            in ("confirmed", "progress", "to_close")
        )
        if not productions:
            raise UserError(
                _("No hay órdenes pendientes para enviar a almacén.")
            )
        produced = self._capacity_productions_to_send()
        pending = productions - produced
        productions = produced
        if not productions:
            raise UserError(_("No hay órdenes con rollos activos y el turno finalizado para enviar a almacén."))
        for order in productions:
            order._sync_qty_with_rollos()
        partials = productions.filtered(
            lambda order: float_compare(
                order.qty_producing, order.product_qty,
                precision_rounding=order.product_uom_id.rounding,
            ) < 0
        )
        result = productions.with_context(
            active_model="mrp.production",
            active_ids=productions.ids,
            active_id=productions[:1].id,
            skip_backorder=True,
            mo_ids_to_backorder=partials.ids,
            line_report_capacity_completion_plan_id=self.id,
        ).button_mark_done()
        if isinstance(result, dict):
            return result
        if pending:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Rollos enviados a almacén"),
                    "message": _("Órdenes pendientes de envío: %s.")
                    % ", ".join(pending.mapped("name")),
                    "type": "info",
                    "next": {"type": "ir.actions.client", "tag": "reload"},
                },
            }
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_final_production_report_all(self):
        """Generate one final PDF containing every order in the proposal."""
        self.ensure_one()
        if self.state != "closed":
            raise UserError(
                _("Finalice el turno antes de generar el reporte final.")
            )
        turns = self._capacity_closed_turns()
        if not turns:
            raise UserError(
                _("Las órdenes de la propuesta no tienen turnos cerrados.")
            )
        timezone = self.env.user.tz or self.env.context.get("tz") or "UTC"
        return self.env.ref(
            "custom_novici.action_reporte_final_produccion"
        ).with_context(tz=timezone).report_action(turns, config=False)

    def action_print_manufacturing_orders_all(self):
        """Generate the existing manufacturing-order PDF for all plan lines."""
        self.ensure_one()
        productions = self._capacity_productions()
        if not productions:
            raise UserError(
                _("Agregue al menos una orden de fabricación para imprimir.")
            )
        return self.env.ref(
            "custom_novici.action_reporte_mrp_production_custom"
        ).report_action(productions)

    def action_export_rolls_excel_all(self):
        """Export one consolidated roll workbook for every plan order."""
        self.ensure_one()
        if self.state != "closed":
            raise UserError(
                _("Finalice el turno antes de exportar la lista de rollos.")
            )
        turns = self._capacity_execution_closures() or self._capacity_closed_turns()
        if not turns:
            raise UserError(
                _("Las órdenes de la propuesta no tienen turnos cerrados.")
            )
        return self._capacity_create_rolls_excel(turns)

    def _capacity_create_rolls_excel(self, turns):
        from datetime import datetime
        from io import BytesIO
        import base64

        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = _("Listado de Rollos")

        green_fill = PatternFill(
            start_color="4CAF50", end_color="4CAF50", fill_type="solid"
        )
        gray_fill = PatternFill(
            start_color="E0E0E0", end_color="E0E0E0", fill_type="solid"
        )
        archived_fill = PatternFill(
            start_color="FFE5E5", end_color="FFE5E5", fill_type="solid"
        )
        header_font = Font(bold=True, color="FFFFFF", size=11)
        label_font = Font(bold=True)
        archived_font = Font(color="A00000")
        centered = Alignment(horizontal="center", vertical="center")
        border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )
        widths = (20, 20, 48, 32, 12, 14, 22, 21, 14)
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[
                sheet.cell(row=1, column=index).column_letter
            ].width = width

        sheet.merge_cells("A1:I1")
        title = sheet["A1"]
        title.value = _("LISTADO DE ROLLOS - %s") % self.display_name
        title.fill = green_fill
        title.font = header_font
        title.alignment = centered
        title.border = border

        sheet["A3"] = _("Centro de trabajo:")
        sheet["A3"].fill = gray_fill
        sheet["A3"].font = label_font
        sheet["A3"].border = border
        sheet.merge_cells("B3:D3")
        sheet["B3"] = self.workcenter_id.display_name
        sheet["B3"].alignment = centered
        sheet["B3"].border = border
        sheet["E3"] = _("Propuesta:")
        sheet["E3"].fill = gray_fill
        sheet["E3"].font = label_font
        sheet["E3"].border = border
        sheet.merge_cells("F3:I3")
        sheet["F3"] = self.display_name
        sheet["F3"].alignment = centered
        sheet["F3"].border = border

        headers = (
            _("Orden de producción"),
            _("Orden de venta"),
            _("Producto"),
            _("Turno"),
            _("N.º rollo"),
            _("Peso (kg)"),
            _("Usuario"),
            _("Fecha"),
            _("Estado"),
        )
        row = 5
        for column, header in enumerate(headers, start=1):
            cell = sheet.cell(row=row, column=column, value=header)
            cell.fill = green_fill
            cell.font = header_font
            cell.alignment = centered
            cell.border = border

        timezone = pytz.timezone(self.env.user.tz or "UTC")
        wrapped = Alignment(horizontal="left", vertical="center", wrap_text=True)
        rolls = self.env["produccion.rollo.line"].with_context(
            active_test=False
        ).search(
            [("turno_id", "in", turns.ids)],
            order="turno_id, numero_rollo, id",
        )
        row += 1
        active_count = 0
        archived_count = 0
        for roll in rolls:
            production = roll.production_id
            values = (
                production.display_name,
                production.sale_order_id.name or production.origin or "",
                production.product_id.display_name,
                roll.turno_id.display_name,
                roll.numero_rollo or "",
                roll.peso_rollo or 0.0,
                roll.create_uid.display_name,
                self._capacity_local_datetime(roll.create_date, timezone),
                _("Activo") if roll.active else _("ARCHIVADO"),
            )
            for column, value in enumerate(values, start=1):
                cell = sheet.cell(row=row, column=column, value=value)
                cell.alignment = wrapped if column in (3, 4) else centered
                cell.border = border
                if not roll.active:
                    cell.fill = archived_fill
                    cell.font = archived_font
            if roll.active:
                active_count += 1
            else:
                archived_count += 1
            row += 1

        missing = self._capacity_productions() - rolls.production_id
        for production in missing:
            values = (
                production.display_name,
                production.sale_order_id.name or production.origin or "",
                production.product_id.display_name,
                "", "", "", "", "", _("Sin rollos"),
            )
            for column, value in enumerate(values, start=1):
                cell = sheet.cell(row=row, column=column, value=value)
                cell.alignment = wrapped if column in (3, 4) else centered
                cell.border = border
            row += 1

        sheet.freeze_panes = "A6"
        sheet.auto_filter.ref = f"A5:I{max(5, row - 1)}"
        row += 1
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
        sheet.cell(row=row, column=1, value=_("TOTALES"))
        sheet.merge_cells(start_row=row, start_column=5, end_row=row, end_column=6)
        sheet.cell(
            row=row,
            column=5,
            value=_("Activos: %s") % active_count,
        )
        sheet.merge_cells(start_row=row, start_column=7, end_row=row, end_column=9)
        sheet.cell(
            row=row,
            column=7,
            value=_("Archivados: %s") % archived_count,
        )
        for column in (1, 5, 7):
            cell = sheet.cell(row=row, column=column)
            cell.fill = gray_fill
            cell.font = label_font
            cell.alignment = centered
            cell.border = border

        output = BytesIO()
        workbook.save(output)
        filename = "Listado_Rollos_%s_%s.xlsx" % (
            self.name.replace("/", "-"),
            datetime.now().strftime("%Y%m%d_%H%M%S"),
        )
        attachment = self.env["ir.attachment"].create(
            {
                "name": filename,
                "type": "binary",
                "datas": base64.b64encode(output.getvalue()),
                "res_model": self._name,
                "res_id": self.id,
                "mimetype": (
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
            }
        )
        output.close()
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/%s?download=true" % attachment.id,
            "target": "self",
        }

    @staticmethod
    def _capacity_local_datetime(value, timezone):
        if not value:
            return ""
        value_utc = value if value.tzinfo else pytz.utc.localize(value)
        return value_utc.astimezone(timezone).strftime("%d/%m/%Y %H:%M")

    def _validate_capacity_start(self):
        self.ensure_one()
        if self.state != "draft":
            raise UserError(_("El turno de esta propuesta ya fue iniciado."))
        self._ensure_required_attribute_filters()
        if not self.line_ids:
            raise UserError(
                _("Agregue al menos una orden de fabricación antes de iniciar.")
            )
        if not self.filters_complete:
            raise UserError(
                _(
                    "Seleccione un valor para Peso, Color y Metros por rollo "
                    "antes de iniciar el turno."
                )
            )
        if self.useful_width_cm <= 0:
            raise UserError(
                _("El centro de trabajo no tiene un ancho útil configurado.")
            )
        if self.over_capacity:
            raise UserError(
                _(
                    "La combinación excede el ancho útil por %.2f cm. "
                    "Ajuste las bandas antes de iniciar."
                )
                % self.excess_width_cm
            )
        if getattr(self.workcenter_id, "working_state", False) == "blocked":
            raise UserError(
                _("El centro de trabajo seleccionado se encuentra bloqueado.")
            )
        for line in self.line_ids:
            line._validate_capacity_execution()

    @api.depends(
        "workcenter_id",
        "workcenter_id.eje_cm",
        "workcenter_id.x_ancho_refile",
        "workcenter_id.x_ancho_util",
    )
    def _compute_workcenter_widths(self):
        for plan in self:
            workcenter = plan.workcenter_id
            total = (
                max(float(workcenter.eje_cm or 0.0), 0.0)
                if workcenter
                else 0.0
            )
            fixed_trim = (
                max(float(workcenter.x_ancho_refile or 0.0), 0.0)
                if workcenter
                else 0.0
            )
            configured_useful = (
                float(workcenter.x_ancho_util or 0.0)
                if workcenter
                else 0.0
            )
            useful = (
                configured_useful
                if configured_useful > 0
                else max(total - fixed_trim, 0.0)
            )
            plan.total_width_cm = total
            plan.useful_width_cm = useful
            plan.fixed_trim_width_cm = fixed_trim

    @api.depends(
        "useful_width_cm",
        "line_ids",
        "line_ids.width_cm",
        "line_ids.lanes",
    )
    def _compute_capacity(self):
        for plan in self:
            values = compute_width_capacity(
                useful_width_cm=plan.useful_width_cm,
                allocations=(
                    {"width_cm": line.width_cm, "lanes": line.lanes}
                    for line in plan.line_ids
                ),
            )
            plan.occupied_width_cm = values["occupied_width_cm"]
            plan.free_width_cm = values["free_width_cm"]
            plan.excess_width_cm = values["excess_width_cm"]
            plan.utilization_percentage = values[
                "utilization_percentage"
            ]
            plan.over_capacity = values["over_capacity"]
            if not plan.line_ids:
                plan.capacity_state = "empty"
            elif values["over_capacity"]:
                plan.capacity_state = "over"
            elif values["free_width_cm"] <= 0.0001:
                plan.capacity_state = "full"
            else:
                plan.capacity_state = "available"

    @api.depends(
        "useful_width_cm",
        "fixed_trim_width_cm",
        "occupied_width_cm",
        "free_width_cm",
        "over_capacity",
        "line_ids.production_id",
        "line_ids.product_id",
        "line_ids.width_cm",
        "line_ids.lanes",
    )
    def _compute_capacity_preview_html(self):
        for plan in self:
            if not plan.workcenter_id:
                plan.capacity_preview_html = False
                continue
            useful = plan.useful_width_cm
            if useful <= 0:
                plan.capacity_preview_html = (
                    '<div class="alert alert-warning">Configure el ancho del eje '
                    "en el centro de trabajo para visualizar la capacidad.</div>"
                )
                continue

            segments = []
            for index, line in enumerate(plan.line_ids):
                occupied = max(line.width_cm, 0.0) * max(line.lanes, 0)
                percentage = occupied / useful * 100.0
                label = escape(
                    line.production_id.name
                    or line.product_id.display_name
                    or _("Producto")
                )
                color = CAPACITY_COLORS[index % len(CAPACITY_COLORS)]
                segments.append(
                    '<div style="flex:0 0 %.4f%%;min-width:42px;height:76px;'
                    "display:flex;align-items:center;justify-content:center;"
                    "text-align:center;padding:4px;color:#fff;font-weight:600;"
                    'background:%s;border-right:2px solid #fff;overflow:hidden;">'
                    "%s<br/>%.2f cm</div>"
                    % (percentage, color, label, occupied)
                )
            if plan.free_width_cm:
                free_percentage = plan.free_width_cm / useful * 100.0
                segments.append(
                    '<div style="flex:0 0 %.4f%%;height:76px;display:flex;'
                    "align-items:center;justify-content:center;text-align:center;"
                    "padding:4px;background:#d8dce2;color:#4b5563;"
                    'font-weight:600;overflow:hidden;">Libre<br/>%.2f cm</div>'
                    % (free_percentage, plan.free_width_cm)
                )
            if not segments:
                segments.append(
                    '<div style="width:100%;height:76px;display:flex;'
                    "align-items:center;justify-content:center;background:#eef0f3;"
                    'color:#6b7280;">Agregue órdenes para simular la carga</div>'
                )

            warning = ""
            if plan.over_capacity:
                warning = (
                    '<div class="alert alert-danger mt-2 mb-0">La combinación '
                    "excede el ancho útil por <strong>%.2f cm</strong>.</div>"
                    % plan.excess_width_cm
                )
            plan.capacity_preview_html = (
                '<div style="margin:8px 0 14px;">'
                '<div style="display:flex;justify-content:space-between;'
                'margin-bottom:6px;"><span>0 cm</span><strong>Ancho útil: '
                "%.2f cm</strong><span>%.2f cm</span></div>"
                '<div style="display:flex;width:100%%;height:78px;overflow:hidden;'
                'border:1px solid #aeb3bb;background:#eef0f3;">%s</div>'
                '<div style="height:8px;background:#b85450;margin-top:6px;"></div>'
                '<div style="text-align:right;color:#8a3d3a;font-size:12px;'
                'margin-top:3px;">Refile fijo: %.2f cm</div>%s</div>'
                % (
                    useful,
                    useful,
                    "".join(segments),
                    plan.fixed_trim_width_cm,
                    warning,
                )
            )

    def _capacity_common_attribute_value(self, attribute_key):
        self.ensure_one()
        item = self.attribute_filter_ids.filtered(
            lambda record: record.attribute_key == attribute_key
        )[:1]
        return item.value_id

    def _capacity_common_attribute_number(self, attribute_key):
        self.ensure_one()
        value = self._capacity_common_attribute_value(attribute_key)
        if not value:
            return 0.0
        match = re.search(r"-?\d+(?:[.,]\d+)?", str(value.name or ""))
        return float(match.group(0).replace(",", ".")) if match else 0.0

    def _capacity_reprocess_roll_quantity(self):
        """Estimate shaft runs from planned or recorded rolls per order."""
        self.ensure_one()
        if self.state != "closed":
            return shaft_runs(
                self.line_ids.mapped("allocated_rolls"), self.line_ids.mapped("lanes"),
            )

        rolls_by_order = {
            closure.production_id.id: len(closure.rollo_ids.filtered("active"))
            for closure in self._capacity_execution_closures()
        }
        lines = self.line_ids.filtered("execution_production_id")
        return shaft_runs(
            (rolls_by_order.get(line.execution_production_id.id, 0) for line in lines),
            lines.mapped("lanes"),
        )

    def _capacity_reprocess_result_values(self, roll_quantity=None):
        self.ensure_one()
        if self.reprocess_production_id:
            lines = self.reprocess_production_id.capacity_reprocess_result_ids
            labels = dict(lines._fields["result_type"]._description_selection(self.env))
            return [
                {
                    "label": labels[line.result_type],
                    "width_cm": line.width_cm,
                    "roll_quantity": line.roll_quantity,
                    "estimated_weight_kg": line.estimated_weight_kg,
                }
                for line in lines
            ]
        rolls = (
            self._capacity_reprocess_roll_quantity()
            if roll_quantity is None
            else roll_quantity
        )
        return compute_reprocess_results(
            fixed_trim_width_cm=self.fixed_trim_width_cm,
            free_width_cm=self.free_width_cm,
            grammage_g_m2=self._capacity_common_attribute_number("weight"),
            meters_per_roll=self._capacity_common_attribute_number(
                "meters_per_roll"
            ),
            roll_quantity=rolls,
        )

    @api.depends(
        "state",
        "fixed_trim_width_cm",
        "free_width_cm",
        "attribute_filter_ids.attribute_key",
        "attribute_filter_ids.value_id",
        "line_ids.allocated_rolls",
        "line_ids.lanes",
        "line_ids.execution_production_id",
        "line_ids.shift_history_id.turn_closure_id.rollo_ids.active",
        "started_at",
        "closed_at",
        "reprocess_production_id.capacity_reprocess_result_ids.width_cm",
        "reprocess_production_id.capacity_reprocess_result_ids.roll_quantity",
        "reprocess_production_id.capacity_reprocess_result_ids.estimated_weight_kg",
    )
    def _compute_reprocess_summary(self):
        for plan in self:
            results = plan._capacity_reprocess_result_values()
            plan.reprocess_roll_quantity = max(
                (result["roll_quantity"] for result in results), default=0.0,
            )
            plan.reprocess_total_width_cm = sum(
                result["width_cm"] for result in results
            )
            plan.reprocess_estimated_weight_kg = sum(
                result["estimated_weight_kg"] for result in results
            )
            plan.can_generate_reprocess = bool(
                plan.state == "closed"
                and results
                and plan.reprocess_estimated_weight_kg > 0
                and not plan.reprocess_production_id
            )

    @api.depends(
        "state",
        "fixed_trim_width_cm",
        "free_width_cm",
        "reprocess_roll_quantity",
        "reprocess_total_width_cm",
        "reprocess_estimated_weight_kg",
        "attribute_filter_ids.attribute_key",
        "attribute_filter_ids.value_id",
        "reprocess_production_id.capacity_reprocess_result_ids.width_cm",
        "reprocess_production_id.capacity_reprocess_result_ids.roll_quantity",
        "reprocess_production_id.capacity_reprocess_result_ids.estimated_weight_kg",
    )
    def _compute_reprocess_preview_html(self):
        labels = dict(ATTRIBUTE_FILTER_SELECTION)
        for plan in self:
            results = plan._capacity_reprocess_result_values(
                plan.reprocess_roll_quantity
            )
            if not results:
                plan.reprocess_preview_html = (
                    '<div class="alert alert-info mb-0">No hay ancho de '
                    "refile o sobrante para reprocesar.</div>"
                )
                continue
            attributes = []
            for item in plan.attribute_filter_ids.filtered("value_id"):
                attributes.append(
                    "%s: %s"
                    % (
                        escape(labels.get(item.attribute_key, item.attribute_id.name)),
                        escape(item.value_id.name),
                    )
                )
            rows = []
            for result in results:
                rows.append(
                    "<tr><td>%s</td><td class='text-end'>%.2f cm</td>"
                    "<td class='text-end'>%.2f</td>"
                    "<td class='text-end'>%.3f kg</td></tr>"
                    % (
                        escape(result["label"]),
                        result["width_cm"],
                        result["roll_quantity"],
                        result["estimated_weight_kg"],
                    )
                )
            if plan.reprocess_production_id:
                status = _("Orden creada: %s") % (
                    plan.reprocess_production_id.display_name
                )
            elif plan.state != "closed":
                status = _(
                    "La orden podrá generarse cuando el turno esté finalizado."
                )
            elif not plan.reprocess_roll_quantity:
                status = _(
                    "No se encontraron rollos activos en el cierre de este turno."
                )
            elif not plan.can_generate_reprocess:
                status = _("Revise el gramaje y los metros por rollo de la propuesta.")
            else:
                status = _("Revise las cantidades en Generar reproceso.")
            plan.reprocess_preview_html = (
                '<div class="card border-info mb-3"><div class="card-header">'
                '<strong>Reproceso estimado</strong></div><div class="card-body">'
                '<div class="mb-2">%s</div><table class="table table-sm mb-2">'
                "<thead><tr><th>Resultado</th><th class='text-end'>Ancho</th>"
                "<th class='text-end'>Rollos por resultado</th><th class='text-end'>Peso</th>"
                "</tr></thead><tbody>%s</tbody><tfoot><tr><th>Total</th>"
                "<th class='text-end'>%.2f cm</th><th></th>"
                "<th class='text-end'>%.3f kg</th></tr></tfoot></table>"
                '<small class="text-muted">%s</small></div></div>'
                % (
                    escape(" · ".join(attributes)),
                    "".join(rows),
                    plan.reprocess_total_width_cm,
                    plan.reprocess_estimated_weight_kg,
                    escape(status),
                )
            )

class MrpProduction(models.Model):
    _inherit = "mrp.production"

    def pre_button_mark_done(self):
        if self.env.context.get("line_report_capacity_completion_plan_id"):
            moves = self.move_raw_ids.filtered(
                lambda move: move.state not in ("done", "cancel")
                and move.consumo_real > 0 and not move.picked
            )
            moves.picked = True
        return super().pre_button_mark_done()

    def _split_productions(self, *args, **kwargs):
        # custom_novici clears the components of the new partial orders.
        plan = self.env["debytex.mrp.center.capacity.plan"].browse(
            self.env.context.get("line_report_capacity_completion_plan_id")
        ).exists()
        if not plan:
            return super()._split_productions(*args, **kwargs)
        lines = plan.line_ids.filtered(lambda line: line.execution_production_id in self)
        snapshots = {
            line.execution_production_id: (
                line,
                line.execution_production_id.product_qty,
                line._capacity_component_snapshots(line.execution_production_id),
            )
            for line in lines
        }
        result = super()._split_productions(*args, **kwargs)
        source = self.browse()
        for order in result:
            if order in self:
                source = order
                continue
            if source in snapshots:
                line, previous_qty, components = snapshots[source]
                line._capacity_restore_remainder_components(order, components, previous_qty)
                if not line.remainder_production_id:
                    line.remainder_production_id = order
        return result


class MrpCenterCapacityPlanLine(models.Model):
    _name = "debytex.mrp.center.capacity.plan.line"
    _description = "Orden considerada en capacidad por centro"
    _rec_name = "production_id"
    _order = "sequence, id"

    plan_id = fields.Many2one(
        "debytex.mrp.center.capacity.plan",
        string="Propuesta",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sequence = fields.Integer(default=10)
    company_id = fields.Many2one(
        related="plan_id.company_id", store=True, index=True
    )
    workcenter_id = fields.Many2one(
        related="plan_id.workcenter_id",
        string="Centro de trabajo",
        store=True,
        readonly=True,
    )
    plan_state = fields.Selection(
        related="plan_id.state", string="Estado de la propuesta", readonly=True
    )
    allowed_production_ids = fields.Many2many(
        "mrp.production",
        string="Órdenes compatibles",
        compute="_compute_allowed_productions",
    )
    production_id = fields.Many2one(
        "mrp.production",
        string="Orden de fabricación",
        required=True,
        domain=(
            "[('id', 'in', allowed_production_ids), "
            "('state', 'in', ['confirmed', 'progress']), "
            "('company_id', '=', company_id)]"
        ),
        check_company=True,
        ondelete="cascade",
    )
    product_id = fields.Many2one(
        related="production_id.product_id",
        string="Producto",
        store=True,
        readonly=True,
    )
    product_uom_id = fields.Many2one(
        related="production_id.product_uom_id",
        string="Unidad",
        readonly=True,
    )
    width_cm = fields.Float(
        string="Ancho del producto (cm)",
        help="Se obtiene del producto y puede corregirse para esta propuesta.",
    )
    lanes = fields.Integer(
        string="Bandas en el eje",
        default=1,
        help="Número de posiciones simultáneas que ocupará este producto.",
    )
    allocation_percentage = fields.Float(
        string="Asignar de la orden (%)",
        default=100.0,
        help="Porcentaje de la cantidad pendiente que se propone para este turno.",
    )
    quantity_to_process = fields.Float(
        string="Cantidad a procesar",
        digits="Product Unit of Measure",
        help=(
            "Cantidad exacta que se fabricará en este centro. Si es menor que "
            "la orden, Odoo creará una orden parcial para el remanente."
        ),
    )
    remaining_rolls = fields.Float(
        string="Cantidad disponible",
        compute="_compute_quantities",
        digits="Product Unit of Measure",
    )
    allocated_rolls = fields.Float(
        string="Cantidad propuesta",
        compute="_compute_quantities",
        digits="Product Unit of Measure",
    )
    source_quantity_at_start = fields.Float(
        string="Cantidad original",
        digits="Product Unit of Measure",
        readonly=True,
        copy=False,
    )
    occupied_width_cm = fields.Float(
        string="Ancho ocupado (cm)", compute="_compute_width_results"
    )
    maximum_lanes = fields.Integer(
        string="Máximo individual", compute="_compute_width_results"
    )
    fits_alone = fields.Boolean(
        string="Cabe individualmente", compute="_compute_width_results"
    )
    execution_production_id = fields.Many2one(
        "mrp.production",
        string="Orden iniciada",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    remainder_production_id = fields.Many2one(
        "mrp.production",
        string="Orden remanente",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    shift_history_id = fields.Many2one(
        "debytex.mrp.shift.history",
        string="Turno iniciado",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    attributes_match = fields.Boolean(
        string="Atributos compatibles",
        compute="_compute_shift_actions",
    )
    can_operate_shift = fields.Boolean(
        string="Puede operar el turno",
        compute="_compute_shift_actions",
    )
    can_relabel_roll = fields.Boolean(
        string="Puede reetiquetar",
        compute="_compute_shift_actions",
    )
    can_send_to_stock = fields.Boolean(
        string="Puede enviar a almacén",
        compute="_compute_shift_actions",
    )
    can_generate_outputs = fields.Boolean(
        string="Puede generar reportes",
        compute="_compute_shift_actions",
    )
    can_print_order = fields.Boolean(
        string="Puede imprimir la orden",
        compute="_compute_shift_actions",
    )
    line_report_target_grammage = fields.Float(
        string="Gramaje objetivo (g/m²)"
    )
    line_report_pump_rpm = fields.Float(string="RPM bomba")
    line_report_suction = fields.Char(string="Suction")
    line_report_cooling = fields.Char(string="Cooling")
    line_report_range_hood = fields.Char(string="Range Hood")
    line_report_belt_speed = fields.Float(
        string="Velocidad de banda (m/min)"
    )
    line_report_winder_speed = fields.Float(
        string="Velocidad Winder (m/min)"
    )
    line_report_k_constant = fields.Float(
        string="Constante K (Winder / Banda)",
        compute="_compute_line_report_k_constant",
        digits=(16, 9),
    )
    line_report_spinning_box = fields.Float(string="Spinning Box")
    line_report_temperatures = fields.Char(string="Temperaturas")
    line_report_upper_calender = fields.Float(
        string="Calandra superior (°C)"
    )
    line_report_lower_calender = fields.Float(
        string="Calandra inferior (°C)"
    )
    line_report_calender_pressure = fields.Char(
        string="Presión de calandra"
    )
    line_report_additive = fields.Char(string="Aditivo")
    line_report_additive_code = fields.Char(string="Código de aditivo")
    line_report_additive_percentage = fields.Float(
        string="Porcentaje de aditivo (%)"
    )

    _sql_constraints = [
        (
            "production_unique_per_capacity_plan",
            "unique(plan_id, production_id)",
            "Una orden de fabricación solo puede aparecer una vez en la propuesta.",
        )
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for values in vals_list:
            production = self.env["mrp.production"].browse(
                values.get("production_id")
            ).exists()
            if not production:
                continue
            plan = self.env["debytex.mrp.center.capacity.plan"].browse(
                values.get("plan_id")
            ).exists()
            values.setdefault(
                "width_cm", self._capacity_product_width(production.product_id)
            )
            available = self._capacity_available_quantity(production)
            values.setdefault(
                "quantity_to_process",
                available
                * max(float(values.get("allocation_percentage", 100.0)), 0.0)
                / 100.0,
            )
            parameter_defaults = self._capacity_parameter_defaults(
                production, plan.workcenter_id
            )
            for field_name, value in parameter_defaults.items():
                values.setdefault(field_name, value)
        return super().create(vals_list)

    @api.depends("plan_id.allowed_production_ids")
    def _compute_allowed_productions(self):
        for line in self:
            line.allowed_production_ids = line.plan_id.allowed_production_ids

    @api.depends(
        "plan_state",
        "plan_id.attribute_filter_ids.value_id",
        "production_id.product_id.product_template_attribute_value_ids."
        "product_attribute_value_id",
        "execution_production_id.fecha_inicio_turno",
        "execution_production_id.state",
        "execution_production_id.turno_cierre_ids",
        "shift_history_id.started_at",
    )
    def _compute_shift_actions(self):
        for line in self:
            line.attributes_match = line._matches_required_attributes()
            production = line.execution_production_id
            line.can_operate_shift = bool(
                line.plan_state == "started"
                and production
                and production.fecha_inicio_turno
                and (
                    not line.shift_history_id
                    or line.shift_history_id.started_at == production.fecha_inicio_turno
                )
                and production.state not in ("done", "cancel")
            )
            line.can_relabel_roll = bool(
                line.plan_state == "closed"
                and production
                and not production.fecha_inicio_turno
            )
            line.can_send_to_stock = bool(
                line.plan_state == "closed"
                and production
                and not production.fecha_inicio_turno
                and production.state in ("confirmed", "progress", "to_close")
            )
            line.can_generate_outputs = bool(
                line.plan_state == "closed"
                and production
                and production.turno_cierre_ids
            )
            line.can_print_order = bool(
                line.execution_production_id or line.production_id
            )

    def _matches_required_attributes(self):
        self.ensure_one()
        filters = self.plan_id.attribute_filter_ids.filtered("value_id")
        if not self.plan_id.filters_complete:
            return False
        required_value_ids = filters.mapped("value_id").ids
        variant_values = (
            self.production_id.product_id.product_template_attribute_value_ids
        )
        product_value_ids = variant_values.mapped("product_attribute_value_id").ids
        return has_required_attribute_values(
            product_value_ids, required_value_ids
        )

    def action_register_roll(self):
        self.ensure_one()
        if not self.can_operate_shift:
            raise UserError(
                _("Sólo puede registrar rollos mientras el turno está activo.")
            )
        action = self.execution_production_id.action_open_registro_rollo()
        wizard_view = self.env.ref(
            "custom_novici.view_registro_rollo_wizard_form"
        )
        # The production method does not pin a view, so Odoo may select another
        # registro.rollo.wizard form left in the database by an older version.
        action.update(
            {
                "name": _("Registrar rollo - %s") % self.execution_production_id.display_name,
                "view_id": wizard_view.id,
                "views": [(wizard_view.id, "form")],
                "target": "new",
            }
        )
        action["context"]["default_capacity_plan_line_id"] = self.id
        return action

    def action_relabel_roll(self):
        self.ensure_one()
        if not self.can_relabel_roll:
            raise UserError(
                _(
                    "Sólo puede reetiquetar rollos ya etiquetados después de "
                    "finalizar el turno."
                )
            )
        action = self.env.ref(
            "custom_novici.action_reimpresion_etiqueta_wizard"
        ).sudo().read()[0]
        action["context"] = {
            **self.env.context,
            "default_production_id": self.execution_production_id.id,
        }
        return action

    def _capacity_action_production(self):
        self.ensure_one()
        production = self.execution_production_id or self.production_id
        if not production:
            raise UserError(_("La línea no tiene una orden de fabricación."))
        return production

    def action_send_to_stock(self):
        self.ensure_one()
        if not self.can_send_to_stock:
            raise UserError(
                _("Finalice el turno antes de enviar la orden a almacén.")
            )
        result = self._capacity_action_production().button_mark_done()
        if isinstance(result, dict):
            return result
        return {
            "type": "ir.actions.client",
            "tag": "reload",
        }

    def action_final_production_report(self):
        self.ensure_one()
        if not self.can_generate_outputs:
            raise UserError(
                _("Finalice el turno antes de generar el reporte final.")
            )
        return self._capacity_action_production().action_reporte_final_produccion()

    def action_export_rolls_excel(self):
        self.ensure_one()
        if not self.can_generate_outputs:
            raise UserError(
                _("Finalice el turno antes de exportar la lista de rollos.")
            )
        return self._capacity_action_production().action_export_rollos_excel()

    def action_print_manufacturing_order(self):
        self.ensure_one()
        return self._capacity_action_production().action_reporte_mrp_production_custom()

    @api.depends(
        "production_id",
        "production_id.product_qty",
        "source_quantity_at_start",
        "quantity_to_process",
        "allocation_percentage",
    )
    def _compute_quantities(self):
        for line in self:
            available = line.source_quantity_at_start or (
                self._capacity_available_quantity(line.production_id)
                if line.production_id
                else 0.0
            )
            values = compute_quantity_allocation(
                available_quantity=available,
                quantity_to_process=line.quantity_to_process,
                allocation_percentage=line.allocation_percentage,
            )
            line.remaining_rolls = values["available_quantity"]
            line.allocated_rolls = values["quantity_to_process"]

    @api.depends("width_cm", "lanes", "plan_id.useful_width_cm")
    def _compute_width_results(self):
        for line in self:
            line.occupied_width_cm = max(line.width_cm, 0.0) * max(
                line.lanes, 0
            )
            line.maximum_lanes = maximum_lanes(
                useful_width_cm=line.plan_id.useful_width_cm,
                product_width_cm=line.width_cm,
            )
            line.fits_alone = bool(
                line.width_cm > 0 and line.maximum_lanes >= line.lanes
            )

    @api.onchange("production_id")
    def _onchange_production_id(self):
        if self.production_id:
            self.width_cm = self._capacity_product_width(
                self.production_id.product_id
            )
            available = self._capacity_available_quantity(self.production_id)
            self.quantity_to_process = available
            self.allocation_percentage = 100.0
            defaults = self._capacity_parameter_defaults(
                self.production_id, self.plan_id.workcenter_id
            )
            for field_name, value in defaults.items():
                setattr(self, field_name, value)

    @api.onchange("allocation_percentage")
    def _onchange_allocation_percentage(self):
        if not self.production_id:
            return
        available = self.source_quantity_at_start or (
            self._capacity_available_quantity(self.production_id)
        )
        self.quantity_to_process = (
            available * max(self.allocation_percentage, 0.0) / 100.0
        )

    @api.onchange("quantity_to_process")
    def _onchange_quantity_to_process(self):
        if not self.production_id:
            return
        available = self.source_quantity_at_start or (
            self._capacity_available_quantity(self.production_id)
        )
        self.allocation_percentage = (
            max(self.quantity_to_process, 0.0) / available * 100.0
            if available
            else 0.0
        )

    @api.depends("line_report_winder_speed", "line_report_belt_speed")
    def _compute_line_report_k_constant(self):
        for line in self:
            line.line_report_k_constant = (
                max(line.line_report_winder_speed, 0.0)
                / line.line_report_belt_speed
                if line.line_report_belt_speed > 0
                else 0.0
            )

    @api.onchange("line_report_additive")
    def _onchange_line_report_additive_code(self):
        for line in self:
            line.line_report_additive_code = (
                "GEN00126"
                if (line.line_report_additive or "").strip().lower() == "uv"
                else ""
            )

    @api.constrains(
        "width_cm",
        "lanes",
        "allocation_percentage",
        "quantity_to_process",
        "production_id",
    )
    def _check_capacity_values(self):
        for line in self:
            if line.width_cm <= 0:
                raise ValidationError(
                    _("El ancho del producto debe ser mayor que cero.")
                )
            if line.lanes < 1:
                raise ValidationError(
                    _("Debe asignar al menos una banda del producto.")
                )
            if not 0 < line.allocation_percentage <= 100:
                raise ValidationError(
                    _("El porcentaje asignado debe ser mayor que 0 y hasta 100%.")
                )
            if line.quantity_to_process < 0:
                raise ValidationError(
                    _("La cantidad a procesar no puede ser negativa.")
                )
            if line.production_id and line.quantity_to_process:
                available = line.source_quantity_at_start or (
                    line._capacity_available_quantity(line.production_id)
                )
                rounding = line.production_id.product_uom_id.rounding or 0.01
                if float_compare(
                    line.quantity_to_process,
                    available,
                    precision_rounding=rounding,
                ) > 0:
                    raise ValidationError(
                        _(
                            "La cantidad a procesar de %(order)s no puede exceder "
                            "la cantidad disponible (%(available)s)."
                        )
                        % {
                            "order": line.production_id.display_name,
                            "available": available,
                        }
                    )

    def _validate_capacity_execution(self):
        self.ensure_one()
        production = self.production_id
        if not self._matches_required_attributes():
            raise UserError(
                _(
                    "La orden %(order)s no tiene el mismo Peso, Color y "
                    "Metros por rollo seleccionados en la propuesta."
                )
                % {"order": production.display_name}
            )
        if production.state not in ("confirmed", "progress"):
            raise UserError(
                _(
                    "La orden %(order)s debe estar confirmada o en progreso, "
                    "sin otro turno activo. "
                    "Estado actual: %(state)s."
                )
                % {
                    "order": production.display_name,
                    "state": dict(
                        production._fields["state"]._description_selection(
                            self.env
                        )
                    ).get(production.state, production.state),
                }
            )
        if production.fecha_inicio_turno or (
            production.line_report_active_shift_id
            and production.line_report_active_shift_id.state
            in ("running", "paused")
        ):
            raise UserError(
                _("La orden %s ya tiene un turno activo.")
                % production.display_name
            )
        available = self._capacity_available_quantity(production)
        quantity = self._capacity_processing_quantity(available)
        rounding = production.product_uom_id.rounding or 0.01
        if float_compare(quantity, 0.0, precision_rounding=rounding) <= 0:
            raise UserError(
                _("Indique una cantidad mayor que cero para %s.")
                % production.display_name
            )
        if float_compare(
            quantity, available, precision_rounding=rounding
        ) > 0:
            raise UserError(
                _(
                    "La cantidad indicada para %(order)s excede lo disponible "
                    "(%(available)s %(uom)s)."
                )
                % {
                    "order": production.display_name,
                    "available": available,
                    "uom": production.product_uom_id.display_name,
                }
            )

    def _prepare_capacity_execution(self):
        self.ensure_one()
        production = self.production_id
        available = self._capacity_available_quantity(production)
        quantity = self._capacity_processing_quantity(available)
        rounding = production.product_uom_id.rounding or 0.01
        quantity = float_round(quantity, precision_rounding=rounding)
        self.write(
            {
                "quantity_to_process": quantity,
                "allocation_percentage": (
                    quantity / available * 100.0 if available else 0.0
                ),
                "source_quantity_at_start": available,
            }
        )

        if float_compare(
            quantity, available, precision_rounding=rounding
        ) == 0:
            return production, self.env["mrp.production"]

        component_snapshots = self._capacity_component_snapshots(production)
        remainder_quantity = float_round(
            available - quantity, precision_rounding=rounding
        )
        split_productions = production._split_productions(
            {production: [quantity, remainder_quantity]}
        )
        remainder = (split_productions - production).sorted(
            key=lambda order: (order.backorder_sequence, order.id)
        )[:1]
        if not remainder:
            raise UserError(
                _("No fue posible crear la orden parcial de %s.")
                % production.display_name
            )
        self._capacity_restore_remainder_components(
            remainder, component_snapshots, available
        )
        return production, remainder

    def _start_capacity_execution(self, production, remainder):
        self.ensure_one()
        workcenter = self.plan_id.workcenter_id
        production_values = self._capacity_production_parameter_values()
        production.write(
            {
                **production_values,
                "line_report_parameters_registered": True,
                "line_report_workcenter_ids": [(6, 0, [workcenter.id])],
                "workcenter_id": workcenter.id,
            }
        )
        shifts = production.with_context(
            line_report_skip_material_application=True
        )._line_report_start_workcenter_shifts(
            {workcenter.id: self._capacity_history_parameter_values()}
        )
        shift = shifts.filtered(
            lambda item: item.workcenter_id == workcenter
        )[:1]
        self.write(
            {
                "execution_production_id": production.id,
                "remainder_production_id": remainder.id if remainder else False,
                "shift_history_id": shift.id if shift else False,
            }
        )
        if remainder:
            production.message_post(
                body=_(
                    "La propuesta %(plan)s inició %(quantity)s %(uom)s en "
                    "%(workcenter)s. El remanente quedó en %(remainder)s."
                )
                % {
                    "plan": self.plan_id.name,
                    "quantity": self.quantity_to_process,
                    "uom": production.product_uom_id.display_name,
                    "workcenter": workcenter.display_name,
                    "remainder": remainder.display_name,
                },
                message_type="notification",
            )

    def _capacity_component_snapshots(self, production):
        snapshots = []
        for move in production.move_raw_ids.filtered(
            lambda item: item.state not in ("done", "cancel")
        ):
            values = move.copy_data(
                default=move._get_backorder_move_vals()
            )[0]
            demand = move.product_uom_qty
            if self.env.context.get("line_report_capacity_completion_plan_id") and move.bom_line_id:
                bom_moves = production._get_moves_raw_values()
                planned = sum(
                    item["product_uom_qty"] for item in bom_moves
                    if item.get("bom_line_id") == move.bom_line_id.id
                    and item.get("product_uom") == move.product_uom.id
                )
                demand = planned or move.product_uom_qty
            snapshots.append(
                {
                    "values": values,
                    "demand": demand,
                    "rounding": move.product_uom.rounding or 0.01,
                }
            )
        return snapshots

    def _capacity_restore_remainder_components(
        self, remainder, snapshots, original_quantity
    ):
        """Restore moves removed by custom_novici's split override."""
        if remainder.move_raw_ids or not snapshots or not original_quantity:
            return
        ratio = remainder.product_qty / original_quantity
        move_values = []
        for snapshot in snapshots:
            values = dict(snapshot["values"])
            values.pop("move_line_ids", None)
            values.pop("wizard_line_ids", None)
            demand = float_round(
                snapshot["demand"] * ratio,
                precision_rounding=snapshot["rounding"],
                rounding_method="UP",
            )
            values.update(
                {
                    "name": remainder.name,
                    "origin": remainder._get_origin(),
                    "raw_material_production_id": remainder.id,
                    "production_id": False,
                    "product_uom_qty": demand,
                    "quantity": 0.0,
                    "picked": False,
                    "state": "draft",
                    "workorder_id": False,
                    "consumo_real": 0.0,
                }
            )
            move_values.append(values)
        moves = self.env["stock.move"]
        for values in move_values:
            # custom_novici still overrides create() with the legacy
            # single-record signature, so restore each move separately.
            moves |= self.env["stock.move"].create(values)
        moves._action_confirm(merge=False)
        moves._adjust_procure_method()

    def _capacity_processing_quantity(self, available):
        self.ensure_one()
        return compute_quantity_allocation(
            available_quantity=available,
            quantity_to_process=self.quantity_to_process,
            allocation_percentage=self.allocation_percentage,
        )["quantity_to_process"]

    @api.model
    def _capacity_available_quantity(self, production):
        return max(float(production.product_qty or 0.0), 0.0)

    def _capacity_production_parameter_values(self):
        self.ensure_one()
        return {
            field_name: getattr(self, field_name)
            for field_name in LINE_REPORT_PARAMETER_FIELD_MAP
        }

    def _capacity_history_parameter_values(self):
        self.ensure_one()
        return {
            history_field: getattr(self, production_field)
            for production_field, history_field in (
                LINE_REPORT_PARAMETER_FIELD_MAP.items()
            )
        }

    @api.model
    def _capacity_parameter_defaults(self, production, workcenter):
        history = self.env["debytex.mrp.shift.history"].search(
            [
                ("production_id", "=", production.id),
                ("workcenter_id", "=", workcenter.id),
            ],
            order="started_at desc, id desc",
            limit=1,
        ) if workcenter else self.env["debytex.mrp.shift.history"]
        result = {
            production_field: (
                getattr(history, history_field)
                if history
                else getattr(production, production_field)
            )
            for production_field, history_field in (
                LINE_REPORT_PARAMETER_FIELD_MAP.items()
            )
        }
        if (
            not result["line_report_target_grammage"]
            and not production.line_report_parameters_registered
        ):
            result[
                "line_report_target_grammage"
            ] = production._line_report_default_target_grammage()
        return result

    @api.model
    def _capacity_product_width(self, product):
        direct = getattr(product.product_tmpl_id, "ancho", False)
        if direct:
            return self._capacity_to_number(direct)
        for attribute_value in product.product_template_attribute_value_ids:
            name = self._capacity_normalize(
                attribute_value.attribute_id.name
            ).strip().lower()
            if name == "ancho":
                return self._capacity_to_number(attribute_value.name)
        return 0.0

    @staticmethod
    def _capacity_normalize(value):
        normalized = unicodedata.normalize("NFKD", str(value or ""))
        return "".join(
            character
            for character in normalized
            if not unicodedata.combining(character)
        )

    @staticmethod
    def _capacity_to_number(value):
        match = re.search(r"-?\d+(?:[.,]\d+)?", str(value or ""))
        return float(match.group(0).replace(",", ".")) if match else 0.0


class MrpCenterCapacityPlanAttribute(models.Model):
    _name = "debytex.mrp.center.capacity.plan.attribute"
    _description = "Atributo requerido en propuesta de capacidad"
    _order = "id"

    plan_id = fields.Many2one(
        "debytex.mrp.center.capacity.plan",
        string="Propuesta",
        required=True,
        ondelete="cascade",
        index=True,
    )
    attribute_key = fields.Selection(
        ATTRIBUTE_FILTER_SELECTION,
        string="Parámetro",
        required=True,
        readonly=True,
    )
    attribute_id = fields.Many2one(
        "product.attribute",
        string="Atributo",
        required=True,
        readonly=True,
        ondelete="restrict",
    )
    value_id = fields.Many2one(
        "product.attribute.value",
        string="Valor requerido",
        domain="[('attribute_id', '=', attribute_id)]",
        ondelete="restrict",
    )

    _sql_constraints = [
        (
            "attribute_key_unique_per_capacity_plan",
            "unique(plan_id, attribute_key)",
            "Cada atributo sólo puede aparecer una vez por propuesta.",
        )
    ]

    @api.model_create_multi
    def create(self, vals_list):
        xmlids_by_key = {
            key: xmlid for key, _label, xmlid in REQUIRED_ATTRIBUTE_FILTERS
        }
        for values in vals_list:
            if values.get("attribute_id") or not values.get("attribute_key"):
                continue
            xmlid = xmlids_by_key.get(values["attribute_key"])
            attribute = (
                self.env.ref(xmlid, raise_if_not_found=False) if xmlid else False
            )
            if attribute:
                values["attribute_id"] = attribute.id
        return super().create(vals_list)

    @api.constrains("attribute_id", "value_id")
    def _check_attribute_value(self):
        for item in self:
            if item.value_id and item.value_id.attribute_id != item.attribute_id:
                raise ValidationError(
                    _("El valor seleccionado no pertenece al atributo indicado.")
                )

    @api.constrains("attribute_key", "attribute_id")
    def _check_required_attribute(self):
        xmlids_by_key = {
            key: xmlid for key, _label, xmlid in REQUIRED_ATTRIBUTE_FILTERS
        }
        for item in self:
            xmlid = xmlids_by_key.get(item.attribute_key)
            if not xmlid:
                raise ValidationError(_("El parámetro de atributo no es válido."))
            expected = self.env.ref(
                xmlid, raise_if_not_found=False
            )
            if expected and item.attribute_id != expected:
                raise ValidationError(
                    _("El atributo de este parámetro obligatorio no puede cambiarse.")
                )
