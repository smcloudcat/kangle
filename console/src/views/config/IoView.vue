<script lang="ts" setup>
import ConfigForm from './ConfigForm.vue';
</script>
<template>
    <ConfigForm :item="4" v-slot="{ config }">
        <label v-if="config.max_post_size != null">POST 暂存上限<input name="max_post_size" required v-model="config.max_post_size"></label>
        <label>I/O 工作线程配置<input name="worker_io" type="number" min="0" required v-model="config.worker_io"></label>
        <label>I/O 队列上限配置<input name="max_io" type="number" min="0" required v-model="config.max_io"></label>
        <label>读取缓冲区<output>{{ config.io_buffer }}</output></label>
    </ConfigForm>
</template>
