<script lang="ts" setup>
import ConfigForm from './ConfigForm.vue';
</script>
<template>
    <ConfigForm :item="3" v-slot="{ config }">
        <label>最大连接数<input name="max" type="number" min="0" required v-model="config.max"></label>
        <label>每个 IP 最大连接数<input name="max_per_ip" type="number" min="0" required v-model="config.max_per_ip"></label>
        <label>长连接上限<input name="max_keep_alive" type="number" min="0" required v-model="config.max_keep_alive"></label>
        <label v-if="config.per_ip_deny != null">超限加入拒绝列表<input name="per_ip_deny" type="checkbox" value="1" true-value="1" false-value="0" v-model="config.per_ip_deny"></label>
        <label v-if="config.req_rate != null">每个 IP 请求数 / 秒<output>{{ Number(config.req_rate) || '不限' }}</output></label>
        <label v-if="Number(config.req_rate) > 0">突发请求数<output>{{ Number(config.req_burst) || config.req_rate }}</output></label>
        <label>保留空闲线程上限<input name="min_free_thread" type="number" min="0" required v-model="config.min_free_thread"></label>
        <label v-if="config.process_cpu_usage != null">进程 CPU 限制<input name="process_cpu_usage" type="number" min="0" required v-model="config.process_cpu_usage"></label>
        <label>DNS 工作线程配置<input name="worker_dns" type="number" min="0" required v-model="config.worker_dns"></label>
        <label>协程栈大小<input name="fiber_stack_size" required v-model="config.fiber_stack_size"></label>
    </ConfigForm>
</template>
