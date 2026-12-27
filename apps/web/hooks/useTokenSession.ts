'use client'

import { useEffect, useRef, useState, useCallback } from 'react'

const TOKEN_KEY = 'oc_user_token'
const DEBOUNCE_MS = 400

/** Load the user token and save edits after the debounce period. */
export function useTokenSession() {
  const [hydrated, setHydrated] = useState(false)
  const [tokenInput, setTokenInput] = useState('')
  const [activeToken, setActiveToken] = useState('')
  const [storageNotice, setStorageNotice] = useState<string | null>(null)

  const debounceTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const userEditedRef = useRef(false)

  const persist = useCallback((value: string) => {
    try {
      if (value) localStorage.setItem(TOKEN_KEY, value)
      else localStorage.removeItem(TOKEN_KEY)
      setStorageNotice(null)
    } catch {
      setStorageNotice(value
        ? '이 브라우저에 토큰을 저장하지 못했어. 다음에 값을 바꾸면 다시 시도돼.'
        : '이 브라우저에서 저장된 토큰을 완전히 지우지 못했어. 남은 값이 다음 접속에서 다시 쓰일 수 있어.'
      )
    }
  }, [])

  useEffect(() => {
    // Ignore the old shared key even if the browser blocks its removal.
    try { localStorage.removeItem('oc_api_key') } catch {}
    let initial = ''
    try { initial = localStorage.getItem(TOKEN_KEY) || '' } catch {}
    setTokenInput(initial)
    setActiveToken(initial)
    setHydrated(true)
  }, [])

  useEffect(() => {
    if (!hydrated) return
    if (tokenInput === activeToken) {
      // Retry a failed write or deletion when the user retypes the same value.
      if (storageNotice && userEditedRef.current) persist(tokenInput)
      return
    }
    debounceTimer.current = setTimeout(() => {
      setActiveToken(tokenInput)
      persist(tokenInput)
    }, DEBOUNCE_MS)
    return () => {
      if (debounceTimer.current) clearTimeout(debounceTimer.current)
    }
  }, [tokenInput, activeToken, hydrated, storageNotice, persist])

  const tokenPending = hydrated && tokenInput !== activeToken

  return {
    hydrated,
    tokenInput,
    activeToken,
    tokenPending,
    storageNotice,
    onTokenInputChange: useCallback((value: string) => {
      userEditedRef.current = true
      setTokenInput(value)
    }, []),
  }
}
