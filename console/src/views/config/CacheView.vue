<script lang="ts" setup>
import ConfigForm from './ConfigForm.vue';
function formatDiskCache() {
    if (!window.confirm('确定格式化磁盘缓存目录？')) return;
    const form = document.createElement('form');
    form.method = 'post';
    form.action = '/format_disk_cache_dir.km';
    document.body.appendChild(form);
    form.submit();
}
</script>
<template>
    <ConfigForm :item="1" v-slot="{ config }">
        <label>默认缓存<select name="default" v-model="config.default">
            <option value="1">是</option><option value="0">否</option>
        </select></label>
        <label>内存缓存<input name="memory" required v-model="config.memory"></label>
        <template v-if="config.disk != null">
            <label>磁盘缓存<input name="disk" required v-model="config.disk"></label>
            <label>磁盘缓存目录<input name="disk_dir" v-model="config.disk_dir"></label>
            <button type="button" @click="formatDiskCache">格式化磁盘缓存目录</button>
            <label>磁盘扫描时间<input name="disk_work_time" v-model="config.disk_work_time"></label>
        </template>
        <label>普通对象上限<input name="max_cache_size" required v-model="config.max_cache_size"></label>
        <label v-if="config.max_bigobj_size != null">大对象上限<input name="max_bigobj_size" required v-model="config.max_bigobj_size"></label>
        <label v-if="config.cache_part != null">分片缓存<input type="checkbox" name="cache_part" value="1" true-value="1" false-value="0" v-model="config.cache_part"></label>
        <input v-if="Number(config.cache_part) === 0" type="hidden" name="cache_part" value="0">
        <label>默认缓存时间（秒）<input type="number" min="0" name="refresh_time" required v-model="config.refresh_time"></label>
    </ConfigForm>
</template>
