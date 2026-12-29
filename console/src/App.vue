<script setup lang="ts">
import { RouterLink, RouterView } from 'vue-router'
</script>

<template>
  <table class="shell" width="100%">
    <tr>
      <td class="menu" valign="top">
          <div id="pmalogo">
            <img id="imgpmalogo" src="./assets/logo.gif" alt="kangle">
          </div>
          <table width='100%'>
            <tr>
              <td height=30>
                <RouterLink to='/'>总体信息</RouterLink>
              </td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/request'>请求控制</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/response'>回应控制</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/extend/sserver'>扩展</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/virtualhost'>虚拟主机</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/process'>子进程</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/connect_per_ip'>每IP连接</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/connection'>连接信息</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/config/listen'>配置</RouterLink></td>
            </tr>
            <tr>
              <td height=30><RouterLink to='/reboot'>重起</RouterLink></td>
            </tr>
            <tr>
              <td>
                <a href="/old">旧版</a>
              </td>
            </tr>
          </table>     
      </td>
      <td valign="top">
        <RouterView />
      </td>
    </tr>
  </table>
</template>
<style scoped>
.shell { font: 15px/1.45 system-ui, sans-serif; color: #202b30; }
.menu { width: 160px; padding-right: 1.5rem; }
.menu a { color: #34566e; text-decoration: none; }
.menu a:hover, .menu .router-link-active { color: #356816; text-decoration: underline; }
@media (max-width: 680px) {
  .shell, .shell > tr, .shell > tr > td { display: block; }
  .menu { width: auto; padding: 0 0 .5rem; border-bottom: 1px solid #d1d9dc; }
  .menu table { display: flex; flex-wrap: wrap; column-gap: .9rem; }
  .menu td { white-space: nowrap; }
  #imgpmalogo { width: 112px; }
}
</style>
