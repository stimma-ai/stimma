<template>
  <div class="flex min-w-0 select-none gap-1.5" data-testid="production-timeline" @wheel="onWheel">
    <!-- What each track holds. It moves up and down with the tracks, and takes no room of its own: they decide the height. -->
    <div class="relative flex-none text-content-tertiary" :class="session.keyframes ? 'w-[76px]' : 'w-6'">
      <div ref="glyphsRef" class="absolute inset-x-0 top-0 flex flex-col items-center gap-1 overflow-hidden pb-1" :style="{ height: viewHeight + 'px' }" data-testid="production-glyphs" @scroll="alignSides">
        <div class="sticky top-0 z-20 w-full flex-none bg-surface" :style="{ height: RULER + 'px' }" />
        <div v-for="lane in lanes" :key="lane.id" class="w-full flex-none" :class="lane.id === 'main' && pinned ? 'z-10 bg-surface shadow-[0_0_0_4px_rgb(var(--color-surface-rgb))]' : ''" :style="[{ height: lane.height + 'px' }, pinOf(lane)]" @focusin="onRowFocus($event, lane)">
          <button
            v-if="soundOf(lane).length"
            type="button"
            class="flex h-full w-full flex-col items-center justify-center gap-1.5 rounded-md hover:bg-overlay-light hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="isSilent(lane) ? 'text-content' : ''"
            :title="muteLabel(lane)"
            :aria-label="muteLabel(lane)"
            :aria-pressed="isSilent(lane)"
            :data-mute="lane.id"
            @click="muteLane(lane)"
          >
            <FilmIcon v-if="lane.id === 'main'" class="h-icon-nav w-icon-nav" />
            <component :is="isSilent(lane) ? SpeakerXMarkIcon : lane.id === 'main' ? SpeakerWaveIcon : lane.icon" class="h-icon-nav w-icon-nav" />
          </button>
          <div v-else class="flex h-full w-full items-center justify-center" :title="lane.name">
            <component :is="lane.icon" class="h-icon-nav w-icon-nav" />
          </div>
        </div>
        <!-- The dope sheet's rows: each item, then what of it has keyframes. -->
        <div
          v-if="session.keyframes"
          ref="labelsRef"
          class="flex w-full flex-none flex-col gap-px overflow-hidden"
          :class="pinned ? 'sticky bottom-0 z-10 bg-surface shadow-[0_0_0_4px_rgb(var(--color-surface-rgb))]' : ''"
          :style="{ maxHeight: sheetMax + 'px' }"
          data-testid="production-dope-labels"
          @wheel="onLabelsWheel"
        >
          <div v-if="!sheetRows.length" class="flex-none" :style="{ height: sheetRow + 'px' }" />
          <div
            v-for="row in sheetRows"
            :key="row.key"
            class="flex w-full flex-none items-center gap-0.5 overflow-hidden"
            :style="{ height: sheetRow + 'px' }"
            :data-sheet-label="row.key"
          >
            <span class="min-w-0 flex-1 truncate text-[11px]" :class="row.kind === 'item' ? 'font-medium text-content' : 'pl-1.5 text-content-secondary'" :title="row.label">{{ row.label }}</span>
            <button
              type="button"
              class="flex h-4 w-4 flex-none items-center justify-center rounded text-content-tertiary hover:bg-overlay-strong hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-5 coarse:w-5"
              :title="row.kind === 'item' ? 'Add a keyframe here' : `Add a keyframe here: ${row.label}`"
              :aria-label="row.kind === 'item' ? `Add a keyframe to ${row.label}` : `Add a keyframe here: ${row.label}`"
              :data-add-key="row.key"
              @click.stop="row.kind === 'item' ? sheetRef?.addMenu(row.item.id, $event) : sheetRef?.addAtPlayhead(row.item.id, row.prop!)"
            ><PlusIcon class="h-3 w-3" /></button>
          </div>
        </div>
      </div>
    </div>

    <div
      ref="scrollerRef"
      class="custom-scrollbar min-w-0 flex-1 overflow-auto overscroll-y-contain pb-1"
      data-testid="production-strip"
      :class="dropAt ? 'rounded-md ring-2 ring-accent' : ''"
      @scroll="onScroll"
      @dragover="onDragOver"
      @dragleave="dropAt = null"
      @drop="onDrop"
    >
      <div class="relative isolate flex flex-col gap-1 overflow-x-clip" :style="{ width: innerWidth + 'px' }">
        <!-- Ruler: click or drag to move the playhead. The tracks scroll away under it. -->
        <div class="sticky top-0 flex-none bg-surface" :style="{ zIndex: 280 }">
          <div
            class="relative flex-none cursor-ew-resize touch-none overflow-hidden rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60"
            :style="{ height: RULER + 'px' }"
            role="slider"
            tabindex="0"
            aria-label="Position"
            :aria-valuemin="0"
            :aria-valuemax="Math.round(duration * 10) / 10"
            :aria-valuenow="Math.round(state.t * 10) / 10"
            :aria-valuetext="formatClock(state.t)"
            data-testid="production-ruler"
            @pointerdown="onRulerDown"
          >
            <!-- What plays again and again, when that is not all of it. -->
            <i v-if="editor.loopRange.value" class="absolute inset-y-0 rounded-sm border-x border-live bg-live/20" :style="{ left: x(editor.loopRange.value[0]) + 'px', width: (editor.loopRange.value[1] - editor.loopRange.value[0]) * pps + 'px' }" data-testid="production-loop-range" />
            <i v-for="s in minorTicks" :key="'m' + s" class="absolute bottom-0 h-1 w-px bg-edge-strong/50" :style="{ left: x(s) + 'px' }" />
            <span
              v-for="tick in ticks"
              :key="tick.s"
              class="absolute bottom-0 top-0 whitespace-nowrap border-l border-edge-strong pl-1 font-mono text-[10.5px] leading-4 tabular-nums text-content-tertiary"
              :style="{ left: x(tick.s) + 'px' }"
            >{{ tick.label }}</span>
          </div>
        </div>

        <!-- One lane per track. An empty stretch of a lane moves the playhead, like the ruler. -->
        <div
          v-for="lane in lanes"
          :key="lane.id"
          class="relative flex-none rounded-md"
          :class="lane.id === 'main' && pinned ? 'bg-surface bg-[linear-gradient(var(--color-overlay-light),var(--color-overlay-light))] shadow-[0_0_0_4px_rgb(var(--color-surface-rgb))]' : 'bg-overlay-light'"
          :style="[{ height: lane.height + 'px' }, pinOf(lane)]"
          :data-row="lane.id"
          @focusin="onRowFocus($event, lane)"
          @pointerdown.self="onRulerDown"
        >
          <template v-if="lane.id === 'main'">
            <button
              v-for="(it, i) in rows.main"
              :key="it.id"
              type="button"
              class="flex flex-col"
              :class="[
                blockClass(it),
                drag?.kind === 'move' && drag.id === it.id ? 'cursor-grabbing opacity-80 shadow-lg' : 'cursor-pointer',
              ]"
              :style="[blockStyle(it), { zIndex: drag?.kind === 'move' && drag.id === it.id ? 150 : isSelected(it) ? 100 : i + 1 }]"
              :title="`${label(it)} · ${formatSeconds(place(it).duration)}${frozen(it) > 0 ? `, its last frame held for ${formatSeconds(frozen(it))}` : ''}`"
              :aria-pressed="isSelected(it)"
              :data-item="it.id"
              @pointerdown="onBodyDown($event, it)"
              @click="onBodyClick(it, $event)"
              @dblclick="emit('open', it.id)"
              @contextmenu.prevent.stop="openMenu($event, it)"
            >
              <span class="flex w-full flex-none items-center gap-1.5 overflow-hidden text-[11px] font-medium" :class="barClass(it)" :style="barStyle(it, i)" data-bar>
                <span class="min-w-0 truncate">{{ label(it) }}</span>
                <span v-if="takeCount(it) > 1 && place(it).duration * pps > 110" class="flex flex-none items-center gap-0.5 font-mono text-[10px] tabular-nums opacity-80" :title="`Take ${takeNumber(it)} of ${takeCount(it)}`" data-takes>
                  <Square2StackIcon class="h-3 w-3" />{{ takeNumber(it) }}/{{ takeCount(it) }}
                </span>
                <i v-if="isEdited(it)" class="h-1.5 w-1.5 flex-none rounded-full" :class="isSelected(it) ? 'bg-accent-on' : 'bg-accent-hi'" title="Changed by hand" />
                <span class="ml-auto flex-none font-mono text-[10px] font-normal tabular-nums opacity-70" :class="place(it).duration * pps < 130 ? 'hidden' : ''">{{ formatSeconds(place(it).duration) }}</span>
              </span>
              <span class="relative w-full flex-1 overflow-hidden" :style="mainBackground(it)">
                <!-- Its thumbnail at every place a frame goes: all a still has, and what a clip shows until its frames are here. -->
                <span
                  v-if="it.kind !== 'card'"
                  class="pointer-events-none absolute inset-0 transition-opacity duration-150 motion-reduce:transition-none"
                  :class="stripOf(it)?.state === 'loading' ? 'opacity-70' : ''"
                  :style="thumbTiles(it)"
                  aria-hidden="true"
                  data-thumbs
                />
                <!-- Frames along the shot, from where its window starts. -->
                <Transition enter-active-class="transition-opacity duration-150 motion-reduce:transition-none" enter-from-class="opacity-0" :css="!!stripOf(it)?.fade">
                  <span v-if="stripOf(it)?.state === 'ready'" class="pointer-events-none absolute inset-0 flex overflow-hidden" aria-hidden="true" data-frames>
                    <span v-for="(tile, j) in tiles(it)" :key="j" class="h-full flex-none" :style="tile" />
                  </span>
                </Transition>
                <!-- What is said in it, over its own sound. -->
                <span v-if="words.blocks.value[it.id]" class="absolute inset-x-0 z-10 bg-black/60 text-white" :style="{ height: '15px', bottom: (tall && shotWave(it) ? WAVE : 0) + 'px' }">
                  <BlockWords :block="words.blocks.value[it.id]" :now="words.now.value[it.id]" :on="onWord" shot light />
                </span>
                <!-- Its own sound, to cut by. -->
                <svg v-if="shotWave(it)" class="pointer-events-none absolute inset-x-0 bottom-0 w-full bg-black/45 text-white/85" :style="{ height: WAVE + 'px' }" :viewBox="`0 0 ${shotWave(it)!.w} ${WAVE}`" preserveAspectRatio="none" aria-hidden="true" data-shot-wave>
                  <path :d="shotWave(it)!.d" fill="currentColor" />
                </svg>
                <!-- The last frame held past the end of the clip. -->
                <span
                  v-if="frozen(it) > 0"
                  class="pointer-events-none absolute inset-y-0 right-0 bg-[repeating-linear-gradient(135deg,rgb(var(--color-matte-rgb)/0.6)_0_3px,transparent_3px_7px)]"
                  :style="{ width: Math.min(frozen(it) * pps, place(it).duration * pps) + 'px' }"
                  data-frozen
                />
              </span>
              <!-- Above the frames, or they would cover it. -->
              <i v-if="isSelected(it)" class="pointer-events-none absolute inset-0 rounded-md border-2 border-selection" data-selected />
            </button>

            <!-- Where a dragged shot will land. -->
            <i
              v-if="drag?.kind === 'move' && drag.order"
              class="pointer-events-none absolute -bottom-1 -top-1 w-1 -translate-x-1/2 rounded-full bg-selection"
              :style="{ left: x(drag.layout.at[drag.id]?.start ?? 0) + 'px', zIndex: 260 }"
              data-testid="production-insert"
            />

            <!-- Where clips dragged in from the chat or the library will land. -->
            <i v-if="dropAt" class="pointer-events-none absolute -bottom-1 -top-1 w-1 -translate-x-1/2 rounded-full bg-accent" :style="{ left: x(dropAt.at) + 'px', zIndex: 260 }" data-testid="production-drop" />

            <!-- Each transition, over the stretch both shots are on screen. -->
            <svg
              v-for="m in spans"
              :key="'span-' + m.id"
              class="pointer-events-none absolute bottom-0 overflow-visible"
              :class="joinSelected(m.id) ? 'text-selection' : 'text-content'"
              :style="{ left: m.left + 'px', width: m.width + 'px', top: BAR + 'px', height: frameHeight + 'px', zIndex: 205 }"
              viewBox="0 0 10 10"
              preserveAspectRatio="none"
              aria-hidden="true"
              :data-join-span="m.id"
            >
              <rect width="10" height="10" fill="rgb(var(--color-matte-rgb))" fill-opacity="0.45" />
              <path :d="JOIN_SHAPES[m.kind]" fill="currentColor" fill-opacity="0.35" />
              <rect width="10" height="10" fill="none" stroke="currentColor" stroke-opacity="0.9" stroke-width="1" vector-effect="non-scaling-stroke" />
            </svg>

            <!-- Two handles at every join: the end of the shot going out, the start of the one coming in. The selected shot shows its own. -->
            <span
              v-for="h in handles"
              :key="h.key"
              class="group absolute inset-y-0 flex cursor-ew-resize touch-none coarse:hidden"
              :class="h.side === 'end' ? 'justify-end' : 'justify-start'"
              :style="{ left: h.left + 'px', width: h.width + 'px', zIndex: 210 }"
              :title="h.side === 'end' ? `End of ${h.label}` : `Start of ${h.label}`"
              :data-edge="h.side"
              :data-edge-of="h.id"
              @pointerdown="onTrimDown($event, h.id, h.side)"
              @click.stop
            >
              <i
                class="flex h-full items-center justify-center transition-colors duration-150"
                :class="gripClass(h)"
              ><b class="h-4 w-0.5 rounded-full" :class="gripShown(h) ? 'bg-accent-on' : 'bg-transparent'" /></i>
            </span>

            <!-- The transition at each join: click to change it, drag to move the cut. -->
            <button
              v-for="m in markers"
              :key="'join-' + m.id"
              type="button"
              class="absolute bottom-1 flex h-[18px] w-[18px] -translate-x-1/2 items-center justify-center rounded border touch-none transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-7 coarse:w-7"
              :class="joinSelected(m.id) ? 'border-selection bg-selection text-accent-on' : ['border-edge-strong bg-surface hover:bg-surface-hover hover:text-content', m.kind === 'cut' ? 'text-content-muted' : 'text-content']"
              :style="{ left: m.at + 'px', zIndex: 220 }"
              :title="m.title"
              :aria-label="m.title"
              :aria-pressed="joinSelected(m.id)"
              :data-join="m.id"
              :data-kind="m.kind"
              @pointerdown="onJoinDown($event, m.id)"
              @click.stop="onJoinClick(m.id)"
            >
              <svg viewBox="0 0 10 10" class="h-2.5 w-2.5" aria-hidden="true"><path :d="JOIN_SHAPES[m.kind]" fill="currentColor" /></svg>
            </button>

            <!-- What the drag does, at the edge being dragged. -->
            <span
              v-if="readout"
              class="pointer-events-none absolute whitespace-nowrap rounded bg-matte px-1.5 font-mono text-[11px] leading-5 tabular-nums text-content"
              :style="[readout.style, { top: BAR + 6 + 'px' }]"
              data-testid="production-readout"
            >{{ readout.text }}</span>
          </template>

          <template v-else>
            <button
              v-for="it in lane.items"
              :key="it.id"
              type="button"
              :class="[blockClass(it), isSelected(it) ? 'bg-selection text-accent-on' : lane.kind === 'audio' ? 'bg-accent/25 text-content hover:bg-accent/35' : 'bg-surface-active/70 text-content hover:bg-surface-active']"
              :style="[blockStyle(it), { zIndex: isSelected(it) ? 100 : 1 }]"
              :title="label(it)"
              :aria-pressed="isSelected(it)"
              :data-item="it.id"
              @pointerdown="onSlideDown($event, it)"
              @click="onBodyClick(it, $event)"
              @dblclick="emit('open', it.id)"
              @contextmenu.prevent.stop="openMenu($event, it)"
            >
              <!-- A voice shows its words where they are said, in place of its name. -->
              <BlockWords v-if="words.blocks.value[it.id]" :block="words.blocks.value[it.id]" :now="words.now.value[it.id]" :on="onWord" :light="isSelected(it)" />
              <svg v-else-if="wave(it)" class="pointer-events-none absolute inset-0 h-full w-full" :class="isSelected(it) ? 'text-accent-on/50' : 'text-accent/60'" :viewBox="`0 0 ${wave(it)!.w} 28`" preserveAspectRatio="none" aria-hidden="true" data-wave>
                <path :d="wave(it)!.d" stroke="currentColor" stroke-width="1.5" fill="none" />
              </svg>
              <!-- Its beats, for cuts to land on. -->
              <svg v-if="beatMarks(it)" class="pointer-events-none absolute inset-0 h-full w-full" :class="isSelected(it) ? 'text-accent-on/80' : 'text-content/50'" :viewBox="`0 0 ${beatMarks(it)!.w} 28`" preserveAspectRatio="none" aria-hidden="true" data-beats>
                <path :d="beatMarks(it)!.d" stroke="currentColor" stroke-width="1" fill="none" vector-effect="non-scaling-stroke" />
              </svg>
              <!-- How far down it goes, where: under a voice, for one. -->
              <svg v-if="levelLine(it) && !isSelected(it)" class="pointer-events-none absolute inset-0 h-full w-full" :class="isSelected(it) ? 'text-accent-on' : 'text-content'" :viewBox="`0 0 ${levelLine(it)!.w} 28`" preserveAspectRatio="none" aria-hidden="true" data-level>
                <path :d="levelLine(it)!.d" stroke="currentColor" stroke-width="1.5" fill="none" vector-effect="non-scaling-stroke" />
              </svg>
              <!-- Volume: the line is dragged up and down. -->
              <span
                v-if="it.kind === 'audio' && isSelected(it) && !state.picked.length"
                class="absolute inset-x-2 z-10 h-3 -translate-y-1/2 cursor-ns-resize touch-none coarse:hidden"
                :style="{ top: volumeY(it, lane.height) + 'px' }"
                title="Drag for volume"
                data-volume-line
                @pointerdown.stop.prevent="onVolumeDown($event, it as AudioItem, lane.height)"
                @click.stop
              ><i class="absolute inset-x-0 top-1/2 h-0.5 -translate-y-1/2 rounded-full bg-accent-on/80" /><em v-if="volumeDrag?.id === it.id" class="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 rounded bg-matte px-1 font-mono text-[10px] not-italic text-content">{{ formatDb(volumeDrag.db) }}</em></span>
              <!-- Its frames are still being drawn: how far along. -->
              <i
                v-if="editor.frames.progress[it.id] != null"
                class="pointer-events-none absolute bottom-0 left-0 h-0.5 bg-accent transition-[width] duration-150"
                :style="{ width: `${Math.max(4, editor.frames.progress[it.id] * 100)}%` }"
                title="Getting ready to play"
                data-drawing
              />
              <span v-if="!words.blocks.value[it.id]" class="relative flex h-full items-center gap-1.5 px-2 text-[11px] font-medium">
                <span class="truncate">{{ label(it) }}</span>
                <i v-if="isEdited(it)" class="h-1.5 w-1.5 flex-none rounded-full" :class="isSelected(it) ? 'bg-accent-on' : 'bg-accent-hi'" title="Changed by hand" />
              </span>
            </button>
            <!-- The ends of a sound, words or a picture on top: shown on the selected one, there to be pulled on the others too. -->
            <template v-for="it in lane.items" :key="'ends-' + it.id">
              <span
                v-for="side in (state.picked.length ? [] : isSelected(it) || (canSlide(it) && it.duration * pps > 40) ? SIDES : [])"
                :key="side"
                class="absolute inset-y-0 flex cursor-ew-resize touch-none items-center justify-center coarse:hidden"
                :class="[side === 'end' ? 'rounded-r-md' : 'rounded-l-md', isSelected(it) ? 'bg-selection' : 'hover:bg-selection/60']"
                :style="{ left: (side === 'end' ? x(place(it).start + place(it).duration) - HANDLE : x(place(it).start)) + 'px', width: HANDLE + 'px', zIndex: isSelected(it) ? 110 : 2 }"
                :title="side === 'end' ? `End of ${label(it)}` : `Start of ${label(it)}`"
                :data-edge="side"
                :data-edge-of="it.id"
                @pointerdown="onSlideDown($event, it, side)"
                @click.stop="onBodyClick(it, $event)"
              ><b v-if="isSelected(it)" class="h-3 w-0.5 rounded-full bg-accent-on" /></span>
            </template>
          </template>
        </div>

        <div v-if="session.keyframes" class="flex-none" :class="pinned ? 'sticky bottom-0 bg-surface shadow-[0_0_0_4px_rgb(var(--color-surface-rgb))]' : ''" :style="{ zIndex: 270 }">
          <DopeSheet ref="sheetRef" :inert="state.making || undefined" :x="x" :pps="pps" :time-at="timeAt" :catch-on="words.catchKey" :snap-px="SNAP_PX" :max-height="sheetMax" :covered="RULER" @scrolled="onSheetScrolled" />
        </div>

        <!-- What the dragged edge is caught on: a line down every track, and its name where no close-up says it. -->
        <div v-if="caught" class="pointer-events-none absolute inset-y-0" :style="{ left: x(caught.t) + 'px', zIndex: 310 }" data-testid="production-caught">
          <i v-if="caught.stop" class="absolute inset-y-0 w-0.5 -translate-x-1/2 bg-selection" />
          <span
            v-if="!words.closeUp.value && words.label.value"
            class="sticky top-0.5 block w-max whitespace-nowrap rounded px-1.5 text-[11.5px] font-medium leading-5"
            :class="[caught.stop ? 'bg-selection text-accent-on' : 'bg-matte text-content', x(caught.t) - session.scrollLeft > viewWidth - 170 ? '-translate-x-full -ml-1.5' : 'ml-1.5']"
            data-testid="production-words-label"
          >{{ words.label.value }}</span>
        </div>

        <!-- The playhead: a flag in the ruler and a line down every track. -->
        <div class="pointer-events-none absolute inset-y-0 w-0.5 -translate-x-1/2 bg-content shadow-[0_0_0_1px_rgb(var(--color-matte-rgb)/0.7)]" :style="{ left: x(state.t) + 'px', zIndex: 300 }" data-testid="production-playhead">
          <svg viewBox="0 0 12 14" class="sticky top-0 -ml-[5px] block h-3.5 w-3 max-w-none text-content" aria-hidden="true"><path d="M1 0h10a1 1 0 0 1 1 1v7l-6 6-6-6V1a1 1 0 0 1 1-1z" fill="currentColor" /></svg>
        </div>
      </div>
    </div>
    <WordsCloseUp v-if="words.closeUp.value" v-bind="words.closeUp.value" />

    <!-- Always in reach, past the last shot. -->
    <div class="relative w-8 flex-none">
      <div ref="addRef" class="absolute inset-x-0 top-0 flex flex-col gap-1 overflow-hidden pb-1" :style="{ height: viewHeight + 'px' }" @scroll="alignSides">
        <div class="sticky top-0 z-20 flex-none bg-surface" :style="{ height: RULER + 'px' }" />
        <template v-for="lane in lanes" :key="lane.id">
          <button
            v-if="lane.id === 'main'"
            type="button"
            class="flex w-full flex-none items-center justify-center rounded-md bg-overlay-light text-content-secondary transition-colors duration-150 hover:bg-overlay-strong hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :style="[{ height: lane.height + 'px' }, pinOf(lane)]"
            title="Add clips, words or sound"
            aria-label="Add clips, words or sound"
            data-testid="production-add-end"
          @focusin="onRowFocus($event, lane)"
            @click.stop="emit('add', $event.currentTarget as HTMLElement)"
          ><PlusIcon class="h-icon-nav w-icon-nav" /></button>
          <div v-else class="flex-none" :style="{ height: lane.height + 'px' }" />
        </template>
        <div v-if="session.keyframes" class="flex-none" :style="{ height: sheetShown + 'px' }" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
// The strip: one row per kind of item, at a scale that only zoom and Fit
// change. Dragging a join's handles trims the shot on that side, with the
// rest of the video following live and the picture showing the edge frame;
// dragging a shot's body moves it along the main track.
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Component } from 'vue'
import { FilmIcon, MusicalNoteIcon, PlusIcon, SpeakerWaveIcon, SpeakerXMarkIcon, Square2StackIcon, Square3Stack3DIcon } from '@heroicons/vue/24/outline'
import { useMediaApi } from '../composables/useMediaApi'
import { getDroppedMediaIds } from '../composables/useDragPreview'
import { draggedMediaType } from '../stores/dragStore'
import TextIcon from './TextIcon.vue'
import DopeSheet from './DopeSheet.vue'
import BlockWords from './BlockWords.vue'
import WordsCloseUp from './WordsCloseUp.vue'
import { useWords } from './useWords'
import { CATCH_PX } from './words'
import type { AudioItem, Override, OverrideKey, TimelineItem, VisualItem } from './types'
import {
  beatTimes, canSlide, dropIndex, formatClock, formatDb, formatSeconds, frameFloor, isEdited, isLayer, itemLabel, moveManyTo, packRows, planRoll, planSlide, planSoundTrim, planTextTrim, planTrim, previewLayout, rowsOf, rulerLabel, rulerStep,
  isBed, sourceTime, transitionOf, type Layout, type RollPlan, type Side, type SlidePlan, type TrimPlan,
} from './timeline'
import { setOverride } from './edits'
import { fetchBeats, fetchPeaks, framesUrl } from './api'
import { Player } from './player'
import { useShotFrames } from './shotFrames'
import { useEditor } from './useProductionEditor'
import { textLead } from './timeline'

const props = withDefaults(defineProps<{
  /** There is height to spare: the shots' frames are drawn larger. */
  tall?: boolean
  /** The most room the dope sheet takes; past it, its rows scroll. */
  sheetHeight?: number
}>(), { tall: false, sheetHeight: 200 })
const emit = defineEmits<{ open: [id: string]; menu: [at: { x: number; y: number; id: string }]; add: [at: HTMLElement] }>()
const SIDES: Side[] = ['start', 'end']

const PAD = 8
const HANDLE = 10
const RULER = 24
/** The bar with a shot's name, over its frames. */
const BAR = 18
const SNAP_PX = CATCH_PX
const editor = useEditor()
const state = editor.state
const session = editor.session
const { getThumbnailUrl } = useMediaApi()

const scrollerRef = ref<HTMLElement | null>(null)
const sheetRef = ref<InstanceType<typeof DopeSheet> | null>(null)
const sheetRows = computed(() => sheetRef.value?.rows ?? [])
const sheetRow = computed(() => sheetRef.value?.ROW ?? 22)
/** At least three rows, whatever the room. */
const sheetMax = computed(() => Math.max(3 * 23 - 1, props.sheetHeight))
/** The room its rows take now. */
const sheetShown = computed(() => Math.min(sheetMax.value, Math.max(1, sheetRows.value.length) * (sheetRow.value + 1) - 1))
const labelsRef = ref<HTMLElement | null>(null)
function onSheetScrolled(top: number) {
  if (labelsRef.value) labelsRef.value.scrollTop = top
}
function onLabelsWheel(e: WheelEvent) {
  if (!sheetRef.value?.takesWheel(e)) return
  e.stopPropagation()
  sheetRef.value.scrollBy(e.deltaY)
}
const viewWidth = ref(300)
const viewHeight = ref(0)
const rows = computed(() => rowsOf(state.timeline))
const frameHeight = computed(() => (props.tall ? 64 : 44))
/** The tracks in use, top layer first, as they are stacked in the picture; sound last. */
const lanes = computed(() => {
  const { text, overlay, main, audio } = rows.value
  // What overlaps gets a row each, so nothing hides behind something else.
  const packed = (id: 'text' | 'overlay' | 'audio' | 'voice', name: string, icon: Component, height: number, items: TimelineItem[]) =>
    packRows(items).map((row, i, all) => ({ id: i ? `${id}-${i + 1}` : id, kind: id === 'voice' ? 'audio' : id as string, name, icon, height: all.length > 1 ? Math.min(height, row.some(i => words.blocks.value[i.id]) ? 28 : 22) : height, items: row }))
  return [
    ...packed('text', 'Text', TextIcon, props.tall ? 26 : 22, text),
    ...packed('overlay', 'Picture-in-picture', Square3Stack3DIcon, props.tall ? 26 : 22, overlay),
    ...(main.length ? [{ id: 'main', kind: 'main', name: 'Shots', icon: FilmIcon as Component, height: BAR + frameHeight.value, items: main as TimelineItem[] }] : []),
    // Music and lines keep rows of their own, so a row goes on meaning the same thing.
    ...packed('audio', 'Music', MusicalNoteIcon, props.tall ? 34 : 28, audio.filter(isBed)),
    ...packed('voice', 'Voices and effects', SpeakerWaveIcon, props.tall ? 34 : 28, audio.filter(a => !isBed(a))),
  ]
})
type Lane = (typeof lanes.value)[number]

// ---- more rows than there is room for --------------------------------------------------
// The tracks scroll up and down under the ruler. The shots and the dope sheet
// stay in view, as long as that leaves room for a row to scroll past them.

const GAP = 4
const glyphsRef = ref<HTMLElement | null>(null)
const addRef = ref<HTMLElement | null>(null)
const mainRoom = computed(() => (rows.value.main.length ? BAR + frameHeight.value + GAP : 0))
const sheetRoom = computed(() => (session.keyframes ? sheetShown.value + GAP : 0))
const pinned = computed(() => viewHeight.value >= RULER + GAP + mainRoom.value + sheetRoom.value + 30)
const pinOf = (lane: Lane) => (lane.id === 'main' && pinned.value ? { position: 'sticky' as const, top: `${RULER + GAP}px`, bottom: `${sheetRoom.value}px`, zIndex: 270 } : {})
/** The glyphs and the button for more are beside what they belong to. */
function alignSides() {
  for (const side of [glyphsRef.value, addRef.value]) if (side && scrollerRef.value) side.scrollTop = scrollerRef.value.scrollTop
}
/** Scrolls to a row whose middle is out of sight, or, to see the `whole` of it, any part. */
function showRow(id: string, whole = false) {
  const el = scrollerRef.value
  const row = el?.querySelector<HTMLElement>(`[data-row="${id}"]`)
  if (!el || !row || (id === 'main' && pinned.value)) return
  const main = lanes.value.findIndex(l => l.id === 'main')
  const under = lanes.value.findIndex(l => l.id === id) > main
  const above = RULER + GAP + (pinned.value && under ? mainRoom.value : 0)
  const below = pinned.value ? sheetRoom.value + (under ? 0 : mainRoom.value) : 0
  const middle = row.offsetTop + row.offsetHeight / 2 - el.scrollTop
  const room = el.clientHeight - above - below
  const tight = row.offsetHeight > room
  // Of a row taller than the room, at least what is drawn in its middle.
  const margin = tight ? 10 : whole ? row.offsetHeight / 2 : 0
  if (middle >= above + margin && middle <= above + room - margin) return
  if (tight) el.scrollTop += middle - above - room / 2
  else if (middle < above + margin) el.scrollTop = row.offsetTop - above
  else el.scrollTop = row.offsetTop + row.offsetHeight + GAP + below - el.clientHeight
}
function onRowFocus(e: FocusEvent, lane: Lane) {
  if ((e.target as HTMLElement).matches(':focus-visible')) showRow(lane.id, true)
}

/** What is heard of a track: its sounds, or the shots' own. */
const soundOf = (lane: Lane) => lane.items.filter((i): i is AudioItem | VisualItem => i.kind === 'audio' || (lane.id === 'main' && i.kind === 'clip' && !!i.has_audio && !i.hold))
const isSilent = (lane: Lane) => soundOf(lane).every(i => i.mute)
const muteLabel = (lane: Lane) => `${isSilent(lane) ? 'Unmute' : 'Mute'} ${lane.id === 'main' ? "the shots' own sound" : lane.name.toLowerCase()}`
// What was silent before all of it was stays so when the rest is heard again.
const quietBefore = session.quietBefore
function muteLane(lane: Lane) {
  const on = !isSilent(lane)
  const items = soundOf(lane)
  if (on) quietBefore.set(lane.id, new Set(items.filter(i => i.mute).map(i => i.id)))
  const keep = on ? null : quietBefore.get(lane.id)
  editor.edit(e => items.filter(i => !keep?.has(i.id)).reduce((next, i) => setOverride(next, i.id, 'mute', on), e))
}
const byId = computed<Record<string, TimelineItem>>(() => Object.fromEntries(rows.value.main.map(m => [m.id, m])))
const fps = computed(() => state.timeline?.fps || 24)
const duration = computed(() => Math.max(0.1, state.timeline?.duration || 0.1))

// ---- scale -----------------------------------------------------------------------------

const fitPps = computed(() => Math.max(40, viewWidth.value - PAD * 2) / duration.value)
const minPps = computed(() => fitPps.value * 0.5)
const maxPps = computed(() => fps.value * 24)
/** Pixels per second: set when the editor opens, on zoom and on Fit; never by an edit. */
const pps = computed(() => session.pps ?? fitPps.value)
const shownDuration = computed(() => Math.max(duration.value, drag.value?.layout.duration ?? 0))
const innerWidth = computed(() => Math.max(viewWidth.value, Math.ceil(shownDuration.value * pps.value + PAD * 2)))
const x = (t: number) => PAD + t * pps.value

let observer: ResizeObserver | null = null
let restored = false
onMounted(() => {
  const el = scrollerRef.value
  if (!el) return
  viewWidth.value = el.clientWidth || viewWidth.value
  viewHeight.value = el.clientHeight
  if (typeof ResizeObserver !== 'undefined') {
    // Out of sight it has no size, which says nothing about the room it will have.
    observer = new ResizeObserver(() => { if (el.clientWidth > 0) { viewWidth.value = el.clientWidth; viewHeight.value = el.clientHeight } })
    observer.observe(el)
  }
})
onBeforeUnmount(() => {
  observer?.disconnect()
  endDrag()
})

// The first timeline fixes the scale; a rebuilt strip goes back to where it was.
async function start() {
  const el = scrollerRef.value
  if (!state.timeline || !el || restored) return
  restored = true
  viewWidth.value = el.clientWidth || viewWidth.value
  if (session.pps == null || session.fitted) session.pps = fitPps.value
  const { scrollLeft, scrollTop } = session
  await nextTick()
  el.scrollLeft = scrollLeft
  el.scrollTop = scrollTop
}
onMounted(start)
watch(() => !!state.timeline, start, { flush: 'post' })

// Until the person zooms, the strip keeps fitting the room it is given (the stage settles its layout after opening).
watch(viewWidth, () => {
  if (session.fitted && restored && !drag.value && state.timeline) session.pps = fitPps.value
})

// Something added or taken out: the whole video is still in view, if it was.
watch(() => rows.value.main.length, () => {
  if (session.fitted && restored && !drag.value) session.pps = fitPps.value
}, { flush: 'post' })

function onScroll() {
  const el = scrollerRef.value
  alignSides()
  if (el && restored) { session.scrollLeft = el.scrollLeft; session.scrollTop = el.scrollTop }
}

async function setPps(next: number, anchor: { t: number; px: number } | null = null) {
  const el = scrollerRef.value
  const value = Math.min(maxPps.value, Math.max(minPps.value, next))
  session.fitted = false
  // Keep a time where it is on screen: the pointer's, or the playhead's when it is in view.
  const px = (t: number) => x(t) - (el?.scrollLeft || 0)
  const keep = anchor || (el && px(state.t) >= 0 && px(state.t) <= el.clientWidth ? { t: state.t, px: px(state.t) } : { t: state.t, px: (el?.clientWidth || 0) / 2 })
  session.pps = value
  await nextTick()
  if (el) el.scrollLeft = Math.max(0, PAD + keep.t * value - keep.px)
}
const zoomBy = (k: number) => setPps(pps.value * k)
async function fitAll() {
  session.pps = fitPps.value
  session.fitted = true
  await nextTick()
  if (scrollerRef.value) scrollerRef.value.scrollLeft = 0
}

function onWheel(e: WheelEvent) {
  const el = scrollerRef.value
  if (!el) return
  if (e.ctrlKey || e.metaKey || e.altKey) {
    e.preventDefault()
    // Not under something being dragged (Alt is held to drag freely).
    if (release || sheetRef.value?.edge) return
    // Beside the strip, over the glyphs: toward its near end.
    const left = el.getBoundingClientRect().left
    const px = Math.min(el.clientWidth, Math.max(0, e.clientX - left))
    setPps(pps.value * Math.exp(-e.deltaY * 0.0025), { t: timeAt(left + px), px })
    return
  }
  const sideways = e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)
  // A plain wheel scrolls the tracks when they don't all fit.
  if (!sideways && el.scrollHeight > el.clientHeight + 1) {
    e.preventDefault()
    el.scrollTop += e.deltaY
    return
  }
  // Else it goes along the video, when there is somewhere to go.
  const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY
  const room = el.scrollWidth - el.clientWidth
  if (room <= 0 || !delta) return
  const next = Math.max(0, Math.min(room, el.scrollLeft + delta))
  if (next !== el.scrollLeft) {
    e.preventDefault()
    el.scrollLeft = next
  }
}

const ticks = computed(() => {
  const step = rulerStep(pps.value)
  const out: Array<{ s: number; label: string }> = []
  const width = innerWidth.value
  for (let s = 0; s <= shownDuration.value + 1e-6; s = Math.round((s + step) * 1000) / 1000) {
    const label = rulerLabel(s, step)
    // A label that would run off the end is left out rather than cut.
    if (x(s) + 6 + label.length * 6.2 > width) break
    out.push({ s, label })
  }
  return out
})

/** Small marks between the labels, where they have room. */
const minorTicks = computed(() => {
  const step = rulerStep(pps.value)
  const minor = step / 5
  if (minor * pps.value < 7) return []
  const out: number[] = []
  for (let i = 0; i * minor <= shownDuration.value + 1e-6 && i < 2000; i++) if (i % 5) out.push(Math.round(i * minor * 1000) / 1000)
  return out
})

defineExpose({
  zoomBy, fitAll,
  canZoomIn: computed(() => pps.value < maxPps.value - 1e-6),
  canZoomOut: computed(() => pps.value > minPps.value + 1e-6),
  toWord: (way: 1 | -1) => words.step(way),
})

// Keep the playhead in view while playing.
watch(() => state.t, (t) => {
  const el = scrollerRef.value
  if (!state.playing || !el || el.scrollWidth <= el.clientWidth) return
  const px = x(t)
  if (px > el.scrollLeft + el.clientWidth - 40 || px < el.scrollLeft) el.scrollLeft = Math.max(0, px - 60)
})

// ---- seeking --------------------------------------------------------------------------

function timeAt(clientX: number) {
  const el = scrollerRef.value!
  const r = el.getBoundingClientRect()
  return (clientX - r.left + el.scrollLeft - PAD) / pps.value
}
function onRulerDown(e: PointerEvent) {
  if (e.button !== 0) return
  const target = e.currentTarget as HTMLElement
  target.setPointerCapture?.(e.pointerId)
  const move = (ev: PointerEvent) => { editor.seek(timeAt(ev.clientX)); words.scrub(timeAt(ev.clientX)) }
  move(e)
  const up = () => {
    words.clear()
    target.removeEventListener('pointermove', move)
    target.removeEventListener('pointerup', up)
    target.removeEventListener('pointercancel', up)
  }
  target.addEventListener('pointermove', move)
  target.addEventListener('pointerup', up)
  target.addEventListener('pointercancel', up)
}

let suppressClick = false
function pick(it: TimelineItem | undefined, focus: 'transition' | null = null) {
  if (!it) return
  if (suppressClick) { suppressClick = false; return }
  editor.select(it.id, focus)
  const tr = transitionOf(it)
  const t = state.t
  const end = it.start + it.duration
  if (focus === 'transition') {
    editor.player.value?.pause()
    editor.seek(frameFloor(Math.min(it.start + tr.duration / 2, end - 0.02), fps.value))
  } else {
    // Land where the item is fully there: past its transition, or past a text's fade.
    const lead = it.kind === 'text' || it.kind === 'graphic' ? textLead(it) : tr.duration
    if (t < it.start + lead || t >= end) {
      editor.player.value?.pause()
      editor.seek(frameFloor(Math.min(it.start + lead + 0.5 / fps.value, end - 0.5 / fps.value), fps.value))
    }
  }
}

// ---- dragging: trims and moves --------------------------------------------------------

interface TrimDrag { kind: 'trim'; id: string; side: Side; plan: TrimPlan; layout: Layout; roll?: boolean; into?: { id: string; plan: TrimPlan } | null }
interface MoveDrag { kind: 'move'; id: string; dt: number; order: string[] | null; index: number; layout: Layout }
interface SlideDrag { kind: 'slide'; id: string; side: Side | null; plan: SlidePlan; layout: Layout }
const drag = shallowRef<TrimDrag | MoveDrag | SlideDrag | null>(null)
let release: (() => void) | null = null

/** Where an item is drawn: where the drag would put it, else where it is. */
function place(it: TimelineItem): { start: number; duration: number } {
  const d = drag.value
  if (d?.kind === 'move' && d.id === it.id) return { start: it.start + d.dt, duration: it.duration }
  return d?.layout.at[it.id] || it
}

function listen(el: HTMLElement, pointerId: number, move: (e: PointerEvent) => void, up: (e: PointerEvent) => void) {
  el.setPointerCapture?.(pointerId)
  const done = (e: PointerEvent) => { cleanup(); up(e) }
  const cancel = () => { cleanup(); endDrag() }
  const cleanup = () => {
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', done)
    el.removeEventListener('pointercancel', cancel)
    release = null
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', done)
  el.addEventListener('pointercancel', cancel)
  release = cleanup
}

function endDrag() {
  release?.()
  drag.value = null
  words.clear()
  volumeDrag.value = null
  editor.player.value?.setPreview(null)
}

function swallowClick() {
  suppressClick = true
  setTimeout(() => { suppressClick = false }, 0)
}

function onTrimDown(e: PointerEvent, id: string, side: Side) {
  if (e.button !== 0) return
  const it = byId.value[id]
  const doc = state.timeline
  if (!it || !doc) return
  e.preventDefault()
  e.stopPropagation()
  editor.player.value?.pause()
  editor.select(it.id)
  const el = scrollerRef.value!
  const x0 = e.clientX + el.scrollLeft
  const edge0 = side === 'end' ? it.start + it.duration : it.start
  const stops = words.stopsForTrim(it, side)
  const update = (clientX: number, free = false) => {
    const dx = clientX + el.scrollLeft - x0
    let dt = dx / pps.value
    // Once it moves, the edge catches on the playhead and on what is said within a few pixels, and an end on the beats of the music.
    const stop = Math.abs(dx) >= 1 ? words.catchAt(edge0 + dt, stops, free) : null
    if (stop) dt = stop.t - edge0
    const plan = planTrim(it, side, dt, doc.fps)
    drag.value = { kind: 'trim', id, side, plan, layout: previewLayout(doc, { durations: { [id]: plan.duration } }) }
    const now = drag.value.layout.at[id]
    // A start stays where it is, and the shot moves under it.
    words.show(side === 'end' ? now.start + now.duration : now.start, stop, dt - (side === 'end' ? 1 : -1) * (plan.duration - it.duration))
    showEdge(it, side, plan)
  }
  update(e.clientX)
  listen(e.currentTarget as HTMLElement, e.pointerId, ev => update(ev.clientX, ev.altKey), () => {
    const d = drag.value
    endDrag()
    swallowClick()
    if (!d || d.kind !== 'trim' || !d.plan.changed) return
    const ov = (it.ov || {}) as Record<string, unknown>
    editor.edit(e2 => {
      let next = e2
      for (const [key, value] of Object.entries(d.plan.edits as Override)) {
        // A hold of nothing where there was none stays unset.
        if (key === 'freeze' && !value && ov.freeze == null && e2.overrides[id]?.freeze == null && !(it as VisualItem).freeze) continue
        next = setOverride(next, id, key as OverrideKey, value as any)
      }
      return next
    })
    // The playhead lands inside the shot, at the edge that was moved.
    const at = d.layout.at[id]
    const f = 1 / doc.fps
    editor.seek(side === 'end' ? Math.max(at.start, at.start + at.duration - f) : at.start)
  })
}

/** Drag a join: the cut moves, the shots around it make up for it, and the rest of the video stays where it is. */
function onJoinDown(e: PointerEvent, id: string) {
  if (e.button !== 0) return
  const main = rows.value.main
  const i = main.findIndex(m => m.id === id)
  const doc = state.timeline
  const el = scrollerRef.value
  if (i < 1 || !doc || !el) return
  e.stopPropagation()
  const [out, into] = [main[i - 1], main[i]]
  const x0 = e.clientX + el.scrollLeft
  let roll: RollPlan | null = null
  const stops = words.stopsForCut()
  listen(e.currentTarget as HTMLElement, e.pointerId, ev => {
    const dx = ev.clientX + el.scrollLeft - x0
    if (!drag.value && Math.abs(dx) < 4) return
    if (!drag.value) editor.player.value?.pause()
    const stop = words.catchAt(into.start + dx / pps.value, stops, ev.altKey)
    const dt = stop ? stop.t - into.start : dx / pps.value
    roll = planRoll(out, into, dt, doc.fps)
    const durations = { [out.id]: roll.out.duration, [into.id]: roll.into ? roll.into.duration : into.duration - roll.moved }
    drag.value = { kind: 'trim', id: out.id, side: 'end', plan: roll.out, layout: previewLayout(doc, { durations }), roll: true, into: roll.into && { id: into.id, plan: roll.into } }
    words.show(into.start + roll.moved, stop)
    showEdge(out, 'end', roll.out)
  }, () => {
    const d = drag.value
    endDrag()
    if (!d) return
    swallowClick()
    const plan = roll
    if (!plan || Math.abs(plan.moved) < 0.5 / doc.fps) return
    editor.edit(e2 => [[out, plan.out], [into, plan.into]].reduce((next, pair) => {
      const [it, trim] = pair as [TimelineItem, TrimPlan | null]
      return Object.entries(trim?.edits || {}).reduce((n, [key, value]) =>
        (key === 'freeze' && !value && !(it as VisualItem).freeze ? n : setOverride(n, it.id, key as OverrideKey, value as any)), next)
    }, e2))
    editor.seek(into.start + plan.moved)
  })
}
function onJoinClick(id: string) {
  if (suppressClick) { suppressClick = false; return }
  pick(byId.value[id], 'transition')
}

/** While an edge is dragged, the picture shows the frame at it. */
function showEdge(it: TimelineItem, side: Side, plan: TrimPlan) {
  const p = editor.player.value
  if (!p) return
  if (it.kind === 'clip' && !it.hold) {
    p.setPreview(side === 'end'
      ? { id: it.id, src: Math.max(plan.srcIn, plan.srcOut - 1e-4), until: plan.srcOut }
      : { id: it.id, src: plan.srcIn, until: plan.srcOut })
  } else {
    p.setPreview({ id: it.id, src: it.kind === 'clip' ? it.src_in : 0 })
  }
}

function onBodyDown(e: PointerEvent, it: TimelineItem) {
  if (e.button !== 0 || e.pointerType === 'touch') return
  const doc = state.timeline
  if (!doc || rows.value.main.length < 2) return
  const el = scrollerRef.value!
  const target = e.currentTarget as HTMLElement
  const x0 = e.clientX + el.scrollLeft
  const ids = rows.value.main.map(m => m.id)
  const base = rows.value.main.map(m => ({ id: m.id, start: m.start, duration: m.duration }))
  // Picked together, they move together.
  const group = state.picked.includes(it.id) ? ids.filter(id => state.picked.includes(id)) : [it.id]
  listen(target, e.pointerId, ev => {
    const dx = ev.clientX + el.scrollLeft - x0
    if (!drag.value && Math.abs(dx) < 4) return
    if (!drag.value) {
      editor.player.value?.pause()
      if (group.length < 2) editor.select(it.id)
    }
    // Near either end of the strip, it scrolls along.
    const r = el.getBoundingClientRect()
    if (ev.clientX > r.right - 24) el.scrollLeft += 8
    else if (ev.clientX < r.left + 24) el.scrollLeft -= 8
    const dt = (ev.clientX + el.scrollLeft - x0) / pps.value
    const index = group.length > 1
      ? dropIndex(base.filter(m => !group.includes(m.id)), '', it.start + it.duration / 2 + dt)
      : dropIndex(base, it.id, it.start + it.duration / 2 + dt)
    const order = moveManyTo(ids, group, index)
    const changed = order.some((id, i) => id !== ids[i])
    drag.value = { kind: 'move', id: it.id, dt, index, order: changed ? order : null, layout: previewLayout(doc, { order }) }
  }, () => {
    const d = drag.value
    endDrag()
    if (!d || d.kind !== 'move') return
    swallowClick()
    if (group.length < 2) editor.select(it.id)
    if (d.order) editor.moveItem(it.id, d.index, group)
    else editor.revealItem(it.id)
  })
}
/** Slide a sound (or words placed in time), or pull one end of a sound. */
function onSlideDown(e: PointerEvent, it: TimelineItem, side: Side | null = null) {
  if (e.button !== 0 || e.pointerType === 'touch' || !canSlide(it)) return
  const doc = state.timeline
  const el = scrollerRef.value
  if (!doc || !el) return
  if (side) { e.preventDefault(); e.stopPropagation() }
  const x0 = e.clientX + el.scrollLeft
  const ends = words.endsForSlide(it, side)
  listen(e.currentTarget as HTMLElement, e.pointerId, ev => {
    const dx = ev.clientX + el.scrollLeft - x0
    if (!drag.value && Math.abs(dx) < 4) return
    if (!drag.value) editor.select(it.id)
    let dt = dx / pps.value
    const on = words.catchEnds(ends, dt, ev.altKey)
    if (on) dt = on.stop.t - on.end.t
    const plan = !side ? planSlide(it, dt, doc.fps, doc.duration)
      : it.kind === 'text' || it.kind === 'graphic' || isLayer(it) ? planTextTrim(it, side, dt, doc.fps, doc.duration) : planSoundTrim(it as AudioItem, side, dt, doc.fps)
    const layout = previewLayout(doc, {})
    layout.at[it.id] = { start: plan.start, duration: plan.duration }
    drag.value = { kind: 'slide', id: it.id, side, plan, layout }
    words.show(plan.start + ((on?.end ?? ends[0]).atEnd ? plan.duration : 0), on?.stop ?? null)
  }, () => {
    const d = drag.value
    endDrag()
    if (!d || d.kind !== 'slide') return
    swallowClick()
    if (!d.plan.changed) return
    editor.edit(e2 => Object.entries(d.plan.edits).reduce((next, [key, value]) => setOverride(next, it.id, key as OverrideKey, value as any), e2), { reveal: it.id })
  })
}

// ---- clips dragged in from the chat or the library --------------------------------------

const dropAt = ref<{ at: number; after: string | null } | null>(null)
function dropPlace(clientX: number) {
  const main = rows.value.main
  const t = timeAt(clientX)
  const i = main.filter(m => m.start + m.duration / 2 < t).length
  return { at: i ? (main[i]?.start ?? main[i - 1].start + main[i - 1].duration) : 0, after: main[i - 1]?.id ?? null }
}
function onDragOver(e: DragEvent) {
  const types = e.dataTransfer?.types || []
  if (!types.includes('application/x-media-ids') && !types.includes('application/x-media-id')) return
  e.preventDefault()
  e.stopPropagation()
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
  dropAt.value = dropPlace(e.clientX)
}
function onDrop(e: DragEvent) {
  const ids = getDroppedMediaIds(e.dataTransfer)
  const sound = draggedMediaType.value === 'audio'
  const place = dropPlace(e.clientX)
  dropAt.value = null
  if (!ids.length) return
  e.preventDefault()
  e.stopPropagation()
  if (sound) { editor.goTo(Math.max(0, timeAt(e.clientX))); editor.addSound(ids[0]) }
  else editor.addClips(ids, place.after)
}

/** With Shift, everything up to it; with Ctrl or Cmd, it as well. */
function onBodyClick(it: TimelineItem, e: MouseEvent) {
  if (suppressClick) { suppressClick = false; return }
  if (e.shiftKey || e.ctrlKey || e.metaKey) return editor.pickAlso(it.id, e.shiftKey)
  // A word takes the playhead to it, and what is selected stays so.
  const word = words.pressed(e)
  if (word) words.goTo(word)
  else pick(it)
}

// ---- drawing --------------------------------------------------------------------------

const label = (it: TimelineItem) => itemLabel(it)
const isSelected = (it: TimelineItem) => state.focus !== 'transition' && (state.selected === it.id || state.picked.includes(it.id))
const joinSelected = (id: string) => state.selected === id && state.focus === 'transition'
const takesOf = (it: TimelineItem) => ('slot' in it && it.slot ? state.timeline?.slots?.[it.slot]?.takes || [] : [])
const takeCount = (it: TimelineItem) => takesOf(it).length
const takeNumber = (it: TimelineItem) => takesOf(it).findIndex(t => 'take' in it && t.id === it.take) + 1

/** The marks for a join, on a 10×10 field: drawn small on its button and stretched over the time it takes. */
const JOIN_SHAPES: Record<string, string> = {
  cut: 'M0 0H4V10H0ZM6 0H10V10H6Z',
  dissolve: 'M0 0L5 5L0 10ZM10 0L5 5L10 10Z',
  wipe: 'M0 0H10L0 10Z',
  dip: 'M0 0L5 10L10 0Z',
}

function openMenu(e: MouseEvent, it: TimelineItem) {
  if (!state.picked.includes(it.id)) {
    editor.select(it.id)
    editor.revealItem(it.id)
  }
  emit('menu', { x: e.clientX, y: e.clientY, id: it.id })
}
function blockStyle(it: TimelineItem) {
  const s = place(it)
  return { left: `${x(s.start)}px`, width: `${Math.max(3, s.duration * pps.value)}px` }
}
function blockClass(it: TimelineItem) {
  return [
    'absolute inset-y-0 overflow-hidden rounded-md text-left transition-colors duration-150',
    'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
    isSelected(it) ? '' : 'shadow-[inset_0_0_0_1px_rgb(var(--color-matte-rgb)/0.6)]',
  ]
}
function barClass(it: TimelineItem) {
  return isSelected(it) ? 'bg-selection text-accent-on' : 'bg-surface-hover text-content'
}
/** A name keeps clear of the grips, and of the part of the bar a neighbor lies over. */
function barStyle(it: TimelineItem, i: number) {
  const main = rows.value.main
  const p = place(it)
  const over = (n: TimelineItem | undefined, side: Side) => {
    if (!n) return 0
    const q = place(n)
    const px = side === 'start' ? q.start + q.duration - p.start : p.start + p.duration - q.start
    // The selected shot is on top; between two others, the later one is.
    return isSelected(n) || side === 'end' ? Math.max(0, px * pps.value) : 0
  }
  const own = isSelected(it)
  const pad = (n: TimelineItem | undefined, side: Side) => `${own ? HANDLE + 4 : 6 + over(n, side)}px`
  return { height: `${BAR}px`, paddingLeft: pad(main[i - 1], 'start'), paddingRight: pad(main[i + 1], 'end') }
}
type Handle = { id: string; side: Side }
const dragging = (h: Handle) => drag.value?.kind === 'trim' && drag.value.id === h.id && drag.value.side === h.side
const gripShown = (h: Handle) => dragging(h) || (!state.picked.length && state.selected === h.id && state.focus !== 'transition')
function gripClass(h: Handle) {
  const round = h.side === 'end' ? 'rounded-r-md' : 'rounded-l-md'
  if (gripShown(h)) return ['w-full bg-selection', round]
  return ['w-1 bg-transparent group-hover:bg-content/80', round]
}
function mainBackground(it: TimelineItem) {
  return { background: it.kind === 'card' ? it.color || '#000' : 'rgb(var(--color-surface-raised-rgb))' }
}

/** Seconds of held last frame at the end of an item, as drawn now. */
function frozen(it: TimelineItem): number {
  const d = drag.value
  if (d?.kind === 'trim' && d.id === it.id) return d.plan.freeze
  return it.kind === 'clip' ? Number(it.freeze) || 0 : 0
}

// Frames for the strip come from one sprite per take; until it is here, and for a take without one, its thumbnail stands in.
const SPRITE_HEIGHT = 64
const { strips, load: loadStrip } = useShotFrames()
// The player's poster: the whole picture, and as a rule already fetched.
const thumbUrl = (it: VisualItem): string => getThumbnailUrl(it.media_id, 512, { mode: 'fit' })
function spriteCount(it: VisualItem) {
  return Math.max(8, Math.min(64, Math.round((it.media_duration || 4) * 4)))
}
const spriteUrl = (it: VisualItem) => framesUrl(it.media_id, spriteCount(it), SPRITE_HEIGHT)
/** The frames of a shot that has more than one to show. */
function stripOf(it: TimelineItem) {
  return it.kind === 'clip' && !it.hold && it.media_duration ? strips[spriteUrl(it)] : undefined
}
watch(() => rows.value.main, (main) => {
  for (const it of main) {
    if (it.kind === 'clip' && !it.hold && it.media_duration) void loadStrip(spriteUrl(it), thumbUrl(it))
  }
}, { immediate: true })

/** How wide a frame is along a shot: its own shape, in whole pixels so that every way of drawing it lands on the same grid. */
function tileWidth(it: VisualItem) {
  const doc = state.timeline!
  const take = doc.slots?.[it.slot]?.takes?.find(t => t.id === it.take)
  return Math.max(4, Math.round(frameHeight.value * (it.media_width || take?.width || doc.width) / (it.media_height || take?.height || doc.height)))
}
function thumbTiles(it: TimelineItem) {
  if (it.kind !== 'clip' && it.kind !== 'still') return {}
  return { background: `url("${thumbUrl(it)}") 0 0 / ${tileWidth(it)}px ${frameHeight.value}px repeat-x` }
}

function tiles(it: TimelineItem): Array<Record<string, string>> {
  const ROW = frameHeight.value
  if (it.kind !== 'clip' || !it.media_duration) return []
  const tw = tileWidth(it)
  const at = place(it)
  const d = drag.value
  // While its edge is dragged, the frames follow the new window.
  const shown: VisualItem = d?.kind === 'trim' && d.id === it.id
    ? { ...it, src_in: d.plan.srcIn, src_out: d.plan.srcOut, start: at.start, duration: at.duration }
    : { ...it, start: at.start, duration: at.duration }
  const width = at.duration * pps.value
  const n = Math.min(200, Math.ceil(width / tw))
  const count = spriteCount(it)
  const url = spriteUrl(it)
  const out: Array<Record<string, string>> = []
  for (let j = 0; j < n; j++) {
    const t = shown.start + ((j + 0.5) * tw) / pps.value
    const s = sourceTime(shown, Math.min(t, shown.start + shown.duration))
    const i = Math.max(0, Math.min(count - 1, Math.floor((s / it.media_duration) * count)))
    out.push({
      width: `${tw}px`,
      backgroundImage: `url("${url}")`,
      backgroundSize: `${tw * count}px ${ROW}px`,
      backgroundPosition: `${-i * tw}px 0`,
      backgroundRepeat: 'no-repeat',
    })
  }
  return out
}

// Waveforms of the sound items, from the sound the player has already decoded.
const peaks = shallowRef<Record<number, Float32Array | null>>({})
watch(() => [editor.player.value, rows.value.audio.map(a => a.media_id).join(',')] as const, ([p]) => {
  if (!p) return
  for (const a of rows.value.audio) {
    if (a.media_id in peaks.value) continue
    peaks.value = { ...peaks.value, [a.media_id]: null }
    void p.peaks(a.media_id).then(v => { peaks.value = { ...peaks.value, [a.media_id]: v } })
  }
}, { immediate: true })

const WAVE = 14
const shotPeaks = shallowRef<Record<number, Float32Array | null>>({})
watch(() => rows.value.main.map(m => (m.kind === 'clip' && m.has_audio && !m.hold ? m.media_id : 0)).join(','), () => {
  for (const m of rows.value.main) {
    if (m.kind !== 'clip' || !m.has_audio || m.hold || m.media_id in shotPeaks.value) continue
    const id = m.media_id
    shotPeaks.value = { ...shotPeaks.value, [id]: null }
    fetchPeaks(id).then(v => { shotPeaks.value = { ...shotPeaks.value, [id]: v } }).catch(() => { /* The shot shows without. */ })
  }
}, { immediate: true })
/** The outline of a shot's own sound over the part it plays, from the bottom up; null when nothing is heard. */
const shotWaves = computed(() => {
  const out: Record<string, { w: number; d: string }> = {}
  for (const it of rows.value.main) {
    if (it.kind !== 'clip' || it.mute || it.hold) continue
    const data = shotPeaks.value[it.media_id]
    let top = 0
    if (data) for (const v of data) if (v > top) top = v
    if (!data || top < 0.02) continue
    const d = drag.value
    const plan = d?.kind !== 'trim' ? null : d.id === it.id ? d.plan : d.into?.id === it.id ? d.into.plan : null
    const at = place(it)
    const from = plan ? plan.srcIn : it.src_in
    const to = plan ? plan.srcOut : it.src_out
    const w = Math.max(1, Math.round(at.duration * pps.value))
    const step = Math.max(2, Math.ceil(w / 1500))
    const parts = [`M0 ${WAVE}`]
    for (let px = 0; px <= w; px += step) {
      const a = from + (px / pps.value) * (it.speed || 1)
      const b = a + (step / pps.value) * (it.speed || 1)
      let v = 0
      if (a < to) for (let i = Math.floor(a * Player.PEAKS_PER_SECOND); i <= Math.floor(b * Player.PEAKS_PER_SECOND); i++) v = Math.max(v, data[i] || 0)
      parts.push(`L${px} ${(WAVE - Math.sqrt(v / top) * (WAVE - 1)).toFixed(1)}`)
    }
    out[it.id] = { w, d: `${parts.join('')}L${w} ${WAVE}Z` }
  }
  return out
})
const shotWave = (it: TimelineItem) => shotWaves.value[it.id] || null

function wave(it: TimelineItem): { w: number; d: string } | null {
  if (it.kind !== 'audio') return null
  const data = peaks.value[(it as AudioItem).media_id]
  if (!data) return null
  // Drawn to the loudest moment of the take, so a quiet one still shows its shape.
  let top = 0
  for (let i = 0; i < data.length; i++) if (data[i] > top) top = data[i]
  if (top <= 0) return null
  const at = place(it)
  const w = Math.max(1, Math.round(at.duration * pps.value))
  const step = 2
  const parts: string[] = []
  for (let px = 0; px < w; px += step) {
    const s = it.src_in + (px / w) * at.duration
    const i = Math.floor(s * Player.PEAKS_PER_SECOND)
    const v = Math.min(1, (data[i] || 0) / top)
    const h = Math.max(0.5, v * 12)
    parts.push(`M${px} ${14 - h}V${14 + h}`)
  }
  return { w, d: parts.join('') }
}

// The beats of the music, by recording; asked for once each.
const beats = shallowRef<Record<number, number[]>>({})
watch(() => rows.value.audio.filter(isBed).map(a => a.media_id).join(), () => {
  for (const a of rows.value.audio) {
    if (!isBed(a) || a.media_id in beats.value) continue
    const id = a.media_id
    beats.value = { ...beats.value, [id]: [] }
    fetchBeats(id).then(v => { beats.value = { ...beats.value, [id]: v } }).catch(() => { /* It plays without. */ })
  }
}, { immediate: true })
/** Where an edge can catch: not when the beats lie so close that there would be no place between them. */
const beatStops = computed(() => {
  const all = beatTimes(state.timeline, beats.value)
  return all.length > 1 && (all[all.length - 1] - all[0]) / (all.length - 1) * pps.value > SNAP_PX * 2.5 ? all : []
})
function beatMarks(it: TimelineItem): { w: number; d: string } | null {
  const own = it.kind === 'audio' ? beats.value[it.media_id] : null
  if (!own || own.length < 2 || it.kind !== 'audio' || (own[1] - own[0]) * pps.value < 6) return null
  const at = place(it)
  const d = own.filter(t => t >= it.src_in && t <= it.src_in + at.duration).map(t => `M${((t - it.src_in) * pps.value).toFixed(1)} 28V21`).join('')
  return d ? { w: Math.max(1, Math.round(at.duration * pps.value)), d } : null
}

// ---- what is said -----------------------------------------------------------------------

const words = useWords({
  scroller: scrollerRef, pps, x, drag, place, isSelected, beats: beatStops,
  peaks: it => (it.kind === 'audio' ? peaks : shotPeaks).value[it.media_id],
  beatsOf: id => beats.value[id],
})
const caught = computed(() => (words.edge.value?.scrub ? null : words.edge.value))
const onWord = computed(() => (caught.value?.stop?.kind === 'word' ? caught.value.stop.word!.key : null))
watch(() => sheetRef.value?.edge, edge => { if (edge) words.show(edge.t, edge.stop); else words.clear() })

// These read the tracks at once, whose heights depend on what is said: so not before `words`.
// What is picked elsewhere, or just added, is in view here too.
watch([() => state.selected, () => lanes.value.find(l => l.items.some(i => i.id === state.selected))?.id], ([, id]) => {
  if (id && !state.playing) showRow(id)
}, { flush: 'post' })
watch([viewHeight, () => lanes.value.length], alignSides, { flush: 'post' })

/** The line of a sound's level along it, when it changes: at the top at full, near the bottom at 24 dB down. */
function levelLine(it: TimelineItem): { w: number; d: string } | null {
  if (it.kind !== 'audio' || !it.envelope?.some(p => p.db < -0.5)) return null
  const at = place(it)
  const w = Math.max(1, Math.round(at.duration * pps.value))
  const y = (db: number) => (3 + Math.min(1, -db / 24) * 20).toFixed(1)
  const pts = it.envelope.map(p => ({ x: (p.t - it.start) * pps.value, y: y(p.db) }))
  return { w, d: `M-2 ${pts[0].y}${pts.map(p => `L${p.x.toFixed(1)} ${p.y}`).join('')}L${w + 2} ${pts[pts.length - 1].y}` }
}

/** How high up a sound's volume is drawn, over the range Properties has. */
const QUIETEST = -40
const LOUDEST = 12
const levelY = (db: number, height: number) => 3 + ((LOUDEST - Math.max(QUIETEST, Math.min(LOUDEST, db))) / (LOUDEST - QUIETEST)) * (height - 6)
/** Under the words of a voice, which take the top of its block. */
const volumeY = (it: TimelineItem, height: number) => (words.blocks.value[it.id] ? 15 + levelY(gainNow(it), height - 15) : levelY(gainNow(it), height))
const volumeDrag = ref<{ id: string; db: number } | null>(null)
const gainNow = (it: TimelineItem) => (volumeDrag.value?.id === it.id ? volumeDrag.value.db : (it as AudioItem).gain_db || 0)
function onVolumeDown(e: PointerEvent, it: AudioItem, height: number) {
  if (e.button !== 0) return
  const from = it.gain_db || 0
  const perPixel = (LOUDEST - QUIETEST) / (height - 6)
  let moved = false
  listen(e.currentTarget as HTMLElement, e.pointerId, ev => {
    const dy = ev.clientY - e.clientY
    if (!moved && Math.abs(dy) < 2) return
    moved = true
    volumeDrag.value = { id: it.id, db: Math.round(Math.max(QUIETEST, Math.min(LOUDEST, Math.min(LOUDEST, from) - dy * perPixel)) * 2) / 2 }
  }, () => {
    const to = volumeDrag.value
    volumeDrag.value = null
    if (moved && to) editor.edit(e2 => setOverride(e2, it.id, 'gain_db', to.db), { reveal: it.id })
  })
}

/** Where two close edges part their handles: at the selected shot's own edge, else halfway. */
function joinAt(out: TimelineItem, into: TimelineItem, end: number, start: number) {
  return isSelected(out) ? end : isSelected(into) ? start : (start + end) / 2
}

/** The grab areas at each join, kept apart where shots overlap by little or nothing. */
const handles = computed(() => {
  const main = rows.value.main
  const out: Array<{ key: string; id: string; side: Side; left: number; width: number; label: string }> = []
  main.forEach((it, i) => {
    const p = place(it)
    const prev = main[i - 1]
    const next = main[i + 1]
    const start = x(p.start)
    const end = x(p.start + p.duration)
    // Too narrow to aim at an end, a shot is there to be moved: zoomed in, or selected, it can be trimmed.
    if (end - start < 26 && drag.value?.id !== it.id && !(isSelected(it) && state.picked.length < 2 && end - start > 12)) return
    const narrow = Math.max(2, Math.min(HANDLE, (end - start) / 3))
    // Start: at a join where the two edges are close, it sits just after the join's middle.
    if (prev) {
      const pe = x(place(prev).start + place(prev).duration)
      const c = pe - start < HANDLE * 2 ? joinAt(prev, it, pe, start) : start
      out.push({ key: `${it.id}:start`, id: it.id, side: 'start', left: c, width: narrow, label: label(it) })
    } else out.push({ key: `${it.id}:start`, id: it.id, side: 'start', left: start, width: narrow, label: label(it) })
    if (next) {
      const ns = x(place(next).start)
      const c = end - ns < HANDLE * 2 ? joinAt(it, next, end, ns) : end
      out.push({ key: `${it.id}:end`, id: it.id, side: 'end', left: c - narrow, width: narrow, label: label(it) })
    } else out.push({ key: `${it.id}:end`, id: it.id, side: 'end', left: end - narrow, width: narrow, label: label(it) })
  })
  return out
})

/** Each join's transition: where its button sits and the time it takes. */
const markers = computed(() => {
  const d = drag.value
  const main = rows.value.main
  // On the way to another place, the joins are in flux.
  if (d?.kind === 'move') return []
  // Between shots drawn too narrow, the buttons of plain cuts would be all there is to take hold of.
  const wide = (m: TimelineItem) => place(m).duration * pps.value > 28
  return main.slice(1).filter((it, i) => d || joinSelected(it.id) || transitionOf(it).kind !== 'cut' || isSelected(it) || isSelected(main[i]) || (wide(it) && wide(main[i]))).map(it => {
    const p = place(it)
    const tr = d && d.kind === 'trim' ? (d.layout.main.find(m => m.id === it.id)?.transition || transitionOf(it)) : transitionOf(it)
    const kinds: Record<string, string> = { cut: 'Cut', dissolve: 'Dissolve', wipe: 'Wipe', dip: 'Dip' }
    const title = tr.kind === 'cut' ? `Cut into ${label(it)}` : `${kinds[tr.kind]} into ${label(it)}, ${formatSeconds(tr.duration)}`
    if (tr.kind === 'cut') return { id: it.id, kind: tr.kind, at: x(p.start), left: x(p.start), width: 0, title }
    const [a, b] = tr.kind === 'dip' ? [p.start - tr.duration / 2, p.start + tr.duration / 2] : [p.start, p.start + tr.duration]
    return { id: it.id, kind: tr.kind, at: x((a + b) / 2), left: x(a), width: (b - a) * pps.value, title }
  })
})
const spans = computed(() => markers.value.filter(m => m.width > 0))

const readout = computed(() => {
  const d = drag.value
  if (!d || d.kind !== 'trim') return null
  const it = byId.value[d.id]
  if (!it) return null
  const change = d.plan.duration - it.duration
  if (d.roll) {
    const at = d.layout.at[d.id]
    const cut = at.start + at.duration
    return { text: `Cut at ${formatClock(cut, true)}`, style: { left: `${x(cut) + 14}px`, zIndex: '240' } }
  }
  const sign = change > 0 ? '+' : change < 0 ? '−' : ''
  let text = `${formatSeconds(d.plan.duration)} (${sign}${formatSeconds(Math.abs(change))})`
  if (d.plan.freeze > 0) text += ` · last frame held ${formatSeconds(d.plan.freeze)}`
  if (d.plan.limited) {
    if (change < 0 || (change === 0 && d.side === 'end')) text += ' · shortest'
    else if (d.side === 'start') text += ' · start of the clip'
    else if (d.plan.freeze > 0) text += ' (longest)'
  }
  const at = d.layout.at[d.id]
  const edge = x(d.side === 'end' ? at.start + at.duration : at.start)
  // Beside the edge, on the side where there is room.
  const left = d.side === 'end' && edge - (scrollerRef.value?.scrollLeft || 0) > 200
  return { text, style: left ? { left: `${edge}px`, transform: 'translateX(calc(-100% - 6px))', zIndex: '240' } : { left: `${edge + 6}px`, zIndex: '240' } }
})
</script>
