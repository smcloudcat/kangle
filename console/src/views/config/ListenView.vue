<script lang="ts" setup>
import ConfigForm from './ConfigForm.vue';
import { onMounted, ref } from "vue";
const configListen = ref(<any[]>[])
const listens = ref(<any[]>[])

function updateConfigListen() {
    fetch('/core.whm?whm_call=get_config_listen&format=json').then((res) => {
        return res.json();
    }).then((json) => { configListen.value = json.result.listen; });

    fetch('/core.whm?whm_call=get_listen&format=json').then((res) => {
        return res.json();
    }).then((json) => { listens.value = json.result.listen; });
}
onMounted(updateConfigListen);
</script>
<template>
    <div class="listeners"><table>
        <tr>
            <td>
                配置侦听
                <table border=1 cellspacing="0">
                    <tr>
                        <td>IP</td>
                        <td>端口</td>
                        <td>服务</td>
                    </tr>
                    <tr v-for="listen in configListen">
                        <td>{{ listen.ip }}</td>
                        <td>{{ listen.port }}</td>
                        <td>{{ listen.type }}</td>
                    </tr>
                </table>
            </td>
            <td>
                成功侦听
                <table border=1 cellspacing="0">
                    <tr>                       
                        <td>IP</td>
                        <td>端口</td>
                        <td>服务</td>
                        <td>协议</td>
                    </tr>
                    <tr v-for="listen in listens">
                        <td>{{ listen.ip }}</td>
                        <td>{{ listen.port }}</td>
                        <td>{{ listen.type }}</td>
                        <td>{{ listen.tcp_ip }}</td>
                    </tr>
                </table>
            </td>
        </tr>
    </table></div>
    <a href="/newlistenform" target="_blank" rel="noopener">新增侦听</a>
    <ConfigForm :item="0" v-slot="{ config }">
        <label>连接超时（秒）<input name="connect_time_out" type="number" min="0" required v-model="config.connect_time_out"></label>
        <label>读写超时（秒）<input name="time_out" type="number" min="5" required v-model="config.time_out"></label>
        <label v-if="config.queue_time_out != null">排队时限（秒，0 关闭）<input type="number" min="0" max="2147483647" name="queue_time_out" required v-model="config.queue_time_out"></label>
        <label>工作线程<input name="worker_thread" type="number" min="0" required v-model="config.worker_thread"></label>
    </ConfigForm>
</template>
<style scoped>
.listeners { overflow-x: auto; max-width: calc(100vw - 200px); margin: 1rem 0; }
.listeners table { white-space: nowrap; border-collapse: collapse; }
.listeners td { padding: 5px 8px; border-color: #d1d9dc; vertical-align: top; }
.listeners table table { margin-top: .6rem; }
.listeners table table tr:first-child { background: #f2f6f7; }
@media (max-width: 850px) {
    .listeners > table > tr > td { display: block; padding: 6px 0; }
}
@media (max-width: 680px) {
    .listeners { max-width: calc(100vw - 28px); }
}
</style>
