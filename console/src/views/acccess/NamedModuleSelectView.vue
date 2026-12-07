<script lang="ts" setup>
import { whm_get } from '@/components/Whm.vue';
import { onMounted, ref, watch } from 'vue';

export interface NamedModuleSelect {
    name: string,
    module: string,
}

const props = defineProps<{ access: string, type: number, vh?: string }>();
const emit = defineEmits<{
    (e: 'select_module', module: NamedModuleSelect): void
}>();
const modules = ref<NamedModuleSelect[]>([]);
let requestId = 0;

async function flush_module() {
    const id = ++requestId;
    modules.value = [];
    const params: Record<string, string | number> = {
        access: props.access,
        type: props.type,
    };
    if (props.vh) {
        params.vh = props.vh;
    }
    try {
        const json = await whm_get('list_available_named_module', params);
        if (id === requestId) {
            modules.value = json.result?.[props.type === 0 ? 'acl' : 'mark'] ?? [];
        }
    } catch {
        // A failed request leaves the current scope empty; scope changes can retry.
        // Ignore failures from older requests, just as we ignore their results.
        if (id === requestId) {
            modules.value = [];
        }
    }
}

function select_module(event: Event) {
    const target = event.target as HTMLSelectElement;
    const module = modules.value.find((item) => item.name === target.value);
    if (module) {
        emit('select_module', module);
    }
    target.value = '';
}

onMounted(flush_module);
watch(() => [props.access, props.type, props.vh], flush_module);
</script>

<template>
    <label>
        {{ type === 0 ? '可用的命名匹配模块' : '可用的命名标记模块' }}
        <select @change="select_module($event)">
            <option value="">--请选择--</option>
            <option v-for="module in modules" :key="module.name" :value="module.name">
                {{ module.name }} ({{ module.module }})
            </option>
        </select>
    </label>
</template>
