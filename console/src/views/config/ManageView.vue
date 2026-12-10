<script lang="ts" setup>
import { whm_get, whm_post } from '@/components/Whm.vue';
import { onMounted, ref } from 'vue';

interface ConfigItem {
    user: string;
    auth_type: string;
    admin_ips: string;
    manage_host: string;
}
const configItem = ref<ConfigItem | null>(null);
const password = ref('');
const message = ref('');
const saving = ref(false);

async function flushConfig() {
    const json = await whm_get('config', { item: 6 });
    if (String(json.status) !== '200') throw new Error(String(json.status || '读取管理设置失败'));
    configItem.value = json.result;
}
async function submitConfig() {
    if (!configItem.value || saving.value) return;
    saving.value = true;
    message.value = '';
    try {
        // Policy-only updates do not need to rotate credentials. Supplying a password
        // keeps the existing credential update path (including username/auth changes).
        const payload = password.value.trim() ? { ...configItem.value, password: password.value, item: '6' } : {
            admin_ips: configItem.value.admin_ips,
            manage_host: configItem.value.manage_host,
            item: '6',
        };
        const json = await whm_post('config_submit', payload);
        if (String(json.status) !== '200') throw new Error(String(json.status || '保存失败'));
        password.value = '';
        message.value = '管理设置已保存；凭据或 Host 策略更改后可能需要重新登录。';
        await flushConfig();
    } catch (error) {
        message.value = error instanceof Error ? error.message : '保存失败';
    } finally {
        saving.value = false;
    }
}
onMounted(() => {
    flushConfig().catch((error) => { message.value = String(error); });
});
</script>
<template>
    <div>
        <p role="status">{{ message }}</p>
        <form v-if="configItem" @submit.prevent="submitConfig">
            <div><label>管理用户名：<input name="user" v-model="configItem.user" autocomplete="username" required></label></div>
            <div><label>管理密码（修改用户名、认证方式或密码时必填）：<input type="password" name="password" v-model="password" autocomplete="new-password"></label></div>
            <div><label>认证方式：<select name="auth_type" v-model="configItem.auth_type">
                <option value="Basic">Basic</option>
                <option value="Digest">Digest</option>
            </select></label></div>
            <div><label>允许管理的 IP：<input name="admin_ips" v-model="configItem.admin_ips"></label></div>
            <div><label>管理 Host 白名单：<input name="manage_host" v-model="configItem.manage_host" size="60"></label></div>
            <p>多个主机名或 IP 地址用 | 或逗号分隔；不含协议或路径。端口会被移除，IPv6 可带方括号。留空不限制 Host，本机固定名称始终允许。</p>
            <p>请保留当前访问主机名，避免保存后无法继续访问。不修改用户名、认证方式或密码时可不填写管理密码。</p>
            <button type="submit" :disabled="saving">{{ saving ? '保存中…' : '保存管理设置' }}</button>
        </form>
    </div>
</template>
