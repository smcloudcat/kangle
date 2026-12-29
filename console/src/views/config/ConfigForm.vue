<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { whm_get, whm_post } from '@/components/Whm.vue';

const props = defineProps<{ item: number }>();
const values = ref<Record<string, string | number>>();
const message = ref('');
const saving = ref(false);
const conflict = ref(false);

async function load() {
    const json = await whm_get('config', { item: props.item });
    if (String(json.status) !== '200' || !json.result) throw new Error('读取配置失败');
    values.value = json.result;
    conflict.value = false;
}

async function reload() {
    if (saving.value) return;
    saving.value = true;
    try {
        await load();
        message.value = '已读取当前配置';
    } catch {
        message.value = '读取配置失败，输入已保留';
    } finally {
        saving.value = false;
    }
}

async function save(event: Event) {
    if (saving.value || conflict.value) return;
    const fields = new FormData(event.currentTarget as HTMLFormElement);
    fields.set('item', String(props.item));
    if (values.value?.config_revision != null) fields.set('config_revision', String(values.value.config_revision));
    saving.value = true;
    message.value = '';
    try {
        const json = await whm_post('config_submit', fields);
        if (String(json.status) !== '200') {
            conflict.value = String(json.status).split(' ', 1)[0] === '409';
            message.value = conflict.value ? '配置已被修改，本次未保存。当前输入已保留。' : `保存失败：${json.status || '服务器未确认'}`;
            return;
        }
        try {
            await load();
            message.value = '配置已保存';
        } catch {
            message.value = '配置已保存，重新读取失败';
        }
    } catch {
        message.value = '未收到保存结果，请刷新确认';
    } finally {
        saving.value = false;
    }
}
onMounted(() => load().catch(() => { message.value = '读取配置失败'; }));
</script>

<template>
    <form v-if="values" @submit.prevent="save">
        <fieldset :disabled="saving">
            <slot :config="values" />
            <button v-if="conflict" type="button" @click="reload">{{ saving ? '读取中' : '放弃输入并重新读取' }}</button>
            <button v-else type="submit">{{ saving ? '保存中' : '保存配置' }}</button>
        </fieldset>
    </form>
    <p v-if="message" role="status">{{ message }}</p>
</template>

<style scoped>
fieldset { margin: 1rem 0; padding: 0; border: 0; min-width: 0; }
fieldset :deep(label) { display: grid; grid-template-columns: 13rem 13rem; align-items: center; gap: .5rem; margin: .6rem 0; }
fieldset :deep(input), fieldset :deep(select) { min-width: 0; max-width: 100%; box-sizing: border-box; min-height: 32px; padding: 4px 7px; border: 1px solid #a5afb7; border-radius: 4px; font: inherit; }
fieldset :deep(input[type=checkbox]) { justify-self: start; width: 18px; min-height: 18px; accent-color: #346a19; }
fieldset :deep(output) { color: #455260; }
fieldset > button { margin-top: .75rem; padding: 7px 15px; font: inherit; color: white; background: #356816; border: 0; border-radius: 4px; cursor: pointer; }
fieldset > button:disabled { opacity: .65; cursor: wait; }
@media (max-width: 680px) {
    fieldset :deep(label) { grid-template-columns: minmax(0, 1fr) minmax(0, 40%); }
    fieldset :deep(input), fieldset :deep(select) { width: 100%; }
}
</style>
