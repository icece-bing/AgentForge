import {defineConfig} from 'vite'
import vue from '@vitejs/plugin-vue'
import {viteSingleFile} from 'vite-plugin-singlefile'
export default defineConfig({
  plugins:[vue(),viteSingleFile()],
  build:{target:'es2020',modulePreload:false,reportCompressedSize:false},
  server:{host:'127.0.0.1',proxy:{'/api':'http://127.0.0.1:8765'}}
})