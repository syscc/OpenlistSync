<script setup>
import { onBeforeUnmount, ref } from "vue";
import { storageAction } from "@/api/storage";
const props = defineProps({ engineId: Number, authorized: Boolean });
const emit = defineEmits(["authorized", "pending"]);
const state = ref("idle"), qr = ref(""), link = ref("");
let epoch = 0, timer;
function reset() { ++epoch; clearTimeout(timer); qr.value = ""; link.value = ""; }
async function start() {
  reset();
  const id = epoch;
  state.value = "loading"; emit("pending", true);
  try {
    const { data } = await storageAction("aliyunAuthStart", { engineId: props.engineId });
    if (id !== epoch) return;
    qr.value = /^(https:\/\/|data:image\/(?:png|jpeg|gif|webp);base64,)/i.test(data.qrCode) ? data.qrCode : "";
    link.value = /^https:\/\//i.test(data.authorizationUrl) ? data.authorizationUrl : "";
    state.value = "pending";
    const delay = Math.max(1, Number(data.pollInterval) || 2) * 1000;
    const deadline = Date.now() + (Number(data.expiresIn) || 300) * 1000;
    const poll = async () => {
      try {
        if (id !== epoch) return;
        if (Date.now() >= deadline) throw Error();
        const result = (await storageAction("aliyunAuthPoll", { engineId: props.engineId, handle: data.handle })).data;
        if (id !== epoch) return;
        if (result.status === "authorized") {
          reset(); state.value = "idle"; emit("authorized", result.config); emit("pending", false);
        } else if (result.status === "pending") timer = setTimeout(poll, delay);
        else throw Error();
      } catch { if (id === epoch) fail(); }
    };
    timer = setTimeout(poll, delay);
  } catch { if (id === epoch) fail(); }
}
function fail() { reset(); state.value = "error"; emit("pending", false); }
onBeforeUnmount(reset);
</script>
<template>
  <div class="authorization">
    <span aria-live="polite">{{ $t(state === 'error' ? 'mount.authError' : state === 'pending' ? 'mount.scanHint' : authorized ? 'mount.authorized' : 'mount.notAuthorized') }}</span>
    <img v-if="qr" :src="qr" :alt="$t('mount.qr')" width="164" height="164" />
    <a v-if="link" :href="link" target="_blank" rel="noopener noreferrer">{{ $t('mount.authPage') }}</a>
    <el-button plain :loading="state === 'loading'" @click="start">{{ $t('mount.startScan') }}</el-button>
  </div>
</template>
<style scoped>.authorization { display: grid; justify-items: start; gap: 8px; } img { object-fit: contain; }</style>
