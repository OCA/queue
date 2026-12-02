/*
    Copyright 2025 Camptocamp SA (https://www.camptocamp.com).
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/
import {Store} from "@mail/core/common/store_service";
import {patch} from "@web/core/utils/patch";

patch(Store.prototype, {
    setup() {
        super.setup(...arguments);
        this.hasQueueJobBatchUserGroup = false;
        this.queueJobBatchCounterBusId = 0;
        this.queueJobBatchCounter = 0;
    },

    initialize() {
        super.initialize(...arguments);
        if (this.self_user?.share === false && this.hasQueueJobBatchUserGroup) {
            this.fetchStoreData("systray_get_queue_job_batches");
        }
    },
});
