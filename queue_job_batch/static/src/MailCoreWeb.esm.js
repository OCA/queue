import {MailCoreWeb} from "@mail/core/web/mail_core_web_service";
import {patch} from "@web/core/utils/patch";

patch(MailCoreWeb.prototype, {
    setup() {
        super.setup();
        this.busService.subscribe(
            "queue.job.batch/updated",
            (payload, {id: notifId}) => {
                if (notifId <= this.store.queueJobBatchCounterBusId) {
                    return;
                }
                if (payload.batch_created) {
                    this.store.queueJobBatchCounter++;
                }
                if (payload.batch_read) {
                    this.store.queueJobBatchCounter = Math.max(
                        this.store.queueJobBatchCounter - 1,
                        0
                    );
                }
            }
        );
    },
});
