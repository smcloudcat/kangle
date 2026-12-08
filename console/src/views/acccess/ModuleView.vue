<script lang="ts" setup>
import { computed } from 'vue';
import { sanitizeModuleHtml } from '../../sanitize-html';
export interface ModuleBase {
  module: string,
  html: string,
  refs?: number,
}

const props = defineProps<{
  module: ModuleBase
}>()

// get_display() output mixes markup with administrator supplied configuration
// values, so it is sanitized rather than injected as raw HTML. The previous
// script re-injection was removed: scripts parsed from innerHTML never execute,
// so it only widened the surface without providing behaviour.
const safeHtml = computed<string>(() => sanitizeModuleHtml(props.module.html))
</script>
<template>
  <div v-html="safeHtml">
  </div>
</template>
