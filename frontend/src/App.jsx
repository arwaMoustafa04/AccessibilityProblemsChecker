import { useEffect, useRef, useState } from 'react'
import UploadScreen from './components/UploadScreen.jsx'
import ProcessingScreen from './components/ProcessingScreen.jsx'
import ResultsScreen from './components/ResultsScreen.jsx'
import { ApiError, processPdf } from './api.js'

// Sends the chosen PDF to POST /process. A rejected file (error response) goes back
// to the upload screen with the API's error; a completed evaluation shows the results.
export default function App() {
  const [screen, setScreen] = useState('upload') // 'upload' | 'processing' | 'results'
  const [file, setFile] = useState(null)
  const [error, setError] = useState(null) // { title, message } shown on the upload screen
  const [result, setResult] = useState(null) // EvaluationResult from POST /process
  const requestId = useRef(0) // ignores a response that arrives after the user restarted
  const firstRender = useRef(true)

  // Each screen replaces the whole page, so tell screen-reader and keyboard users where
  // they are: update the tab title and move focus to the new screen's heading. Not on
  // first load, so focus starts at the top of the page as usual.
  useEffect(() => {
    const titles = {
      upload: error ? `Error: ${error.title}` : null,
      processing: 'Analyzing PDF…',
      results: result ? `Results for ${result.input.file_name}` : null,
    }
    document.title = [titles[screen], 'PDF Accessibility Checker'].filter(Boolean).join(' – ')
  }, [screen, error, result])

  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; return }
    document.querySelector('.page h1')?.focus()
  }, [screen])

  // A new error (rejected PDF, or Analyze with no file): move focus to it so it is read
  // out. Runs after the effect above, so it wins when the upload screen comes back.
  useEffect(() => {
    if (error) document.querySelector('.page .alert-error')?.focus()
  }, [error])

  const restart = () => {
    requestId.current += 1
    setFile(null)
    setError(null)
    setResult(null)
    setScreen('upload')
  }

  const analyze = async () => {
    if (!file) {
      // The button stays enabled (a disabled button cannot be reached with Tab), so explain.
      setError({ title: 'No file selected', message: 'Choose a PDF first, then select Analyze PDF.' })
      return
    }
    const id = ++requestId.current
    setError(null)
    setScreen('processing')
    try {
      const data = await processPdf(file)
      if (id !== requestId.current) return
      setResult(data)
      setScreen('results')
    } catch (err) {
      if (id !== requestId.current) return
      setError(err instanceof ApiError
        ? { title: err.title, message: err.message }
        : { title: 'Something went wrong', message: 'The PDF could not be analyzed. Please try again.' })
      setScreen('upload')
    }
  }

  return (
    <main className="page">
      {screen === 'upload' && (
        <UploadScreen
          file={file}
          onFileChange={(f) => { setFile(f); setError(null) }}
          error={error}
          onAnalyze={analyze}
        />
      )}
      {screen === 'processing' && <ProcessingScreen fileName={file?.name} />}
      {screen === 'results' && result && <ResultsScreen result={result} file={file} onRestart={restart} />}
    </main>
  )
}

