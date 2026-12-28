<script lang="ts" setup>
import Footer from "./FooterView.vue"
</script>
<template>
    <nav aria-label="配置">
        <RouterLink to='listen'>服务</RouterLink>
        <RouterLink to='cache'>缓存</RouterLink>
        <a href="/config?item=2" target="_blank" rel="noopener">日志</a>
        <RouterLink to='resource'>资源限制</RouterLink>
        <RouterLink to='io'>数据交换</RouterLink>
        <a href="/config?item=5" target="_blank" rel="noopener">其它选项</a>
        <RouterLink to='manage'>管理选项</RouterLink>
    </nav>
    <div>
    <RouterView />
    </div>
    <Footer/>
</template>
<style scoped>
nav { display: flex; gap: 0 1rem; flex-wrap: wrap; border-bottom: 1px solid #d1d9dc; }
nav a { color: #34566e; padding: .65rem 0; white-space: nowrap; text-decoration: none; border-bottom: 2px solid transparent; }
nav a:hover, nav .router-link-active { color: #356816; border-color: #659321; }
</style>
