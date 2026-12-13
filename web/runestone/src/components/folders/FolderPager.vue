<!--
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->
<script setup lang="ts">
import { computed } from 'vue'

import Button from '@/components/base/Button.vue'
import { ChevronLeft, ChevronRight } from '@/components/icons'

/**
 * FolderPager — page controls under the paginated top-level list
 *
 * Shown only when the list spans more than one page. Fixed height and
 * fixed-width numbers: paging moves nothing.
 */
const props = defineProps<{
  page: number
  lastPage: number
  from: number
  to: number
  /** Null until the first page has answered. */
  total: number | null
  hasPrev: boolean
  hasNext: boolean
}>()

const emit = defineEmits<{ prev: []; next: [] }>()

const range = computed(() => (props.total ? `${props.from}–${props.to} of ${props.total}` : ''))

/** Room for the widest range at this total ("123–123 of 123"). */
const rangeWidth = computed(() => String(props.total ?? 0).length * 3 + 5)
const pageWidth = computed(() => String(props.lastPage).length * 2 + 'page  of '.length)
</script>

<template>
  <nav
    v-if="lastPage > 1"
    class="flex h-9 shrink-0 items-center gap-3 border-t border-border bg-surface px-3 text-dense"
    aria-label="Pages"
  >
    <span class="tabular text-ink-muted" :style="{ width: `${rangeWidth}ch` }">{{ range }}</span>

    <div class="ml-auto flex items-center gap-2">
      <Button size="row" :disabled="!hasPrev" aria-label="Previous page" @click="emit('prev')">
        <template #icon><ChevronLeft :size="13" :stroke-width="1.5" /></template>
        Previous
      </Button>
      <span
        class="tabular text-center text-ink-secondary"
        :style="{ width: `${pageWidth}ch` }"
        aria-live="polite"
        >page {{ page }} of {{ lastPage }}</span
      >
      <Button size="row" :disabled="!hasNext" aria-label="Next page" @click="emit('next')">
        Next
        <template #icon-trailing><ChevronRight :size="13" :stroke-width="1.5" /></template>
      </Button>
    </div>
  </nav>
</template>
