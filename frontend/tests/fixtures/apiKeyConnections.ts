import { createApp, h } from 'vue'
import ApiKeyProviders from '../../src/components/settings/connections/ApiKeyProviders.vue'
import '../../src/style.css'

createApp({ render: () => h(ApiKeyProviders, { wizard: true }) }).mount('#app')
