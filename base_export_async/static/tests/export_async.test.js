import {expect, test} from "@odoo/hoot";
import {animationFrame} from "@odoo/hoot-mock";
import {
    contains,
    defineModels,
    fields,
    models,
    mountView,
    onRpc,
    patchWithCleanup,
    serverState,
} from "@web/../tests/web_test_helpers";
import {defineMailModels} from "@mail/../tests/mail_test_helpers";
import {download} from "@web/core/network/download";

class Partner extends models.Model {
    foo = fields.Char();

    _records = [
        {id: 1, foo: "blip"},
        {id: 2, foo: "blop"},
    ];
}

class IrExports extends models.Model {
    _name = "ir.exports";
    name = fields.Char();
    resource = fields.Char();
}

defineModels([Partner, IrExports]);
defineMailModels();

async function openExportDialog() {
    await mountView({
        type: "list",
        resModel: "partner",
        arch: `<list><field name="foo"/></list>`,
        loadActionMenus: true,
    });
    await contains(".o_data_row:first-child .o_list_record_selector input").click();
    await contains(".o_control_panel .o_cp_action_menus .dropdown-toggle").click();
    await contains(".dropdown-menu span:contains(Export)").click();
    await animationFrame();
}

function mockExportRoutes() {
    onRpc("/web/export/formats", () => [
        {tag: "csv", label: "CSV"},
        {tag: "xlsx", label: "XLSX"},
    ]);
    onRpc("/web/export/get_fields", () => [
        {
            children: false,
            field_type: "char",
            id: "foo",
            relation_field: null,
            required: false,
            string: "Foo",
            value: "foo",
        },
    ]);
}

test("asynchronous export delays the export of the selection", async () => {
    mockExportRoutes();
    patchWithCleanup(download, {
        _download: () => expect.step("download"),
    });
    onRpc("delay.export", "delay_export", ({args}) => {
        const params = JSON.parse(args[0].data);
        expect.step("delay_export");
        expect(params).toEqual({
            format: "csv",
            model: "partner",
            fields: [{name: "foo", label: "Foo", type: "char"}],
            ids: [1],
            domain: [],
            context: params.context,
            import_compat: false,
            user_ids: [serverState.userId],
        });
        return true;
    });

    await openExportDialog();
    await contains(".o_export_async input").click();
    await contains(".o_select_button").click();

    expect.verifySteps(["delay_export"]);
    // The export dialog is replaced by the confirmation
    expect(".o_dialog").toHaveCount(1);
    expect(".o_dialog .modal-body").toHaveText(
        "You will receive the export file by email as soon as it is finished."
    );
});

test("export without the asynchronous option downloads the file", async () => {
    mockExportRoutes();
    patchWithCleanup(download, {
        _download: (options) => expect.step(options.url),
    });
    onRpc("delay.export", "delay_export", () => expect.step("delay_export"));

    await openExportDialog();
    expect(".o_export_async input").not.toBeChecked();
    await contains(".o_select_button").click();

    expect.verifySteps(["/web/export/csv"]);
});
