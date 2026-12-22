import {AlertDialog} from "@web/core/confirmation_dialog/confirmation_dialog";
import {ExportDataDialog} from "@web/views/view_dialogs/export_data_dialog";
import {_t} from "@web/core/l10n/translation";
import {patch} from "@web/core/utils/patch";
import {user} from "@web/core/user";

patch(ExportDataDialog.prototype, {
    setup() {
        super.setup();
        this.state.async = false;
    },
    onToggleExportAsync(value) {
        this.state.async = value;
    },
    async onClickExportButton() {
        if (!this.state.async || !this.state.exportList.length) {
            return super.onClickExportButton();
        }
        this.state.disabled = true;
        try {
            await this.orm.call("delay.export", "delay_export", [
                {data: JSON.stringify(this.getAsyncExportParams())},
            ]);
        } finally {
            this.state.disabled = false;
        }
        this.dialog.add(AlertDialog, {
            title: _t("Exported Files"),
            body: _t(
                "You will receive the export file by email as soon as it is finished."
            ),
        });
        this.props.close();
    },
    /**
     * Same export parameters as the synchronous download built by
     * useExportRecords, for the export to run as a queue job.
     */
    getAsyncExportParams() {
        const root = this.props.root;
        const exportedFields = this.state.exportList.map((field) => ({
            name: field.name || field.id,
            label: field.label || field.string,
            store: field.store,
            type: field.field_type || field.type,
        }));
        if (this.isCompatible) {
            exportedFields.unshift({name: "id", label: _t("External ID")});
        }
        return {
            format: this.availableFormats[this.state.selectedFormat].tag,
            model: root.resModel,
            fields: exportedFields,
            ids:
                !root.isDomainSelected && root.selection.length > 0
                    ? root.selection.map((record) => record.resId)
                    : false,
            domain: root.domain,
            context: root.context,
            import_compat: this.isCompatible,
            user_ids: [user.userId],
        };
    },
});
