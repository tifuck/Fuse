// The account initials stay in place until the saved look is available.
// Choices use the same profile for their cards and before/after preview.
export function createAvatar(net, slots) {
  let current = null;
  let loading = null;

  function accept(profile) {
    current = profile;
    if (!slots.length) return;
    import('../assistant/avatar/render.js').then(({ render }) => {
      if (profile !== current) return;
      slots.forEach((slot, i) => {
        slot.innerHTML = render(profile.avatar, 'idle', { uid: 'account-' + i });
      });
    }).catch(() => {});
  }

  async function get() {
    if (!current) {
      loading ??= net.api('/assistant/entry').finally(() => { loading = null; });
      const { profile } = await loading;
      // A socket update can beat the initial read.
      if (!current) accept(profile);
    }
    return current;
  }

  return { accept, get };
}
