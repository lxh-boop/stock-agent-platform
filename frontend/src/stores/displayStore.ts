import { create } from 'zustand'

// Display preferences contain no account or business data and last for this tab.
export const useDisplayStore = create<{
  fontSize: number; comfortable: boolean; autoNavigation: boolean
  setFontSize: (value: number) => void; toggleDensity: () => void; toggleNavigation: () => void
}>(set => ({
  fontSize: 13, comfortable: false, autoNavigation: true,
  setFontSize: fontSize => set({ fontSize }),
  toggleDensity: () => set(s => ({ comfortable: !s.comfortable })),
  toggleNavigation: () => set(s => ({ autoNavigation: !s.autoNavigation })),
}))
