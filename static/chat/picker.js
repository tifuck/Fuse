// picker feature: composes its submodules and exposes one interface.
import { S, applyModels } from './state.js';
import { createList } from './picker/list.js';
import { createSheet } from './picker/sheet.js';

export function createPicker(ctx) {
  const list = createList({ ...ctx,
    sheet: { closePicker: (...args) => sheet.closePicker(...args), renderPickerButton: (...args) => sheet.renderPickerButton(...args), setHint: (...args) => sheet.setHint(...args), takeSendOnPick: (...args) => sheet.takeSendOnPick(...args) },
  });
  const sheet = createSheet({ ...ctx,
    list,
  });
  async function refreshModels() {
    let data;
    try {
      data = await ctx.net.api("/chat/models");
    } catch (_) {
      sheet.pinHint("models", "Could not load models.", { label: "Retry", run: refreshModels });
      return;
    }
    const active = S.pickerOpen && list.filteredModels()[S.pickerIndex]?.id;
    applyModels(data);
    if (active) S.pickerIndex = list.filteredModels().findIndex((model) => model.id === active);
    sheet.renderPickerButton();
    sheet.modelsHint();
    ctx.composer.syncComposer();
    ctx.context.syncContextMeter();
    if (S.liveMeter?.limit !== ctx.context.modelWindow()) ctx.sidebar.refreshMeter();
  }
  if (S.config.models_refreshing) refreshModels();
  return { ...list, ...sheet };
}
