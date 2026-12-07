import { createApp } from 'vue'
import App from './App.vue'
import router from './router'

import { createCsrfFetch } from './csrf-fetch'

// Only same-origin WHM writes are decorated; explicit CSRF rejection permits
// one safe refresh/retry. Ordinary business permission failures are not replayed.
window.fetch = createCsrfFetch(window.fetch.bind(window), window.location.href)

const app = createApp(App)

app.use(router)
app.mount('#app')
