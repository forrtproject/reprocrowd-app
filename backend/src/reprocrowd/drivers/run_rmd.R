args <- commandArgs(trailingOnly = TRUE)
stopifnot(length(args) %in% c(4L, 5L))
local({
  error_count <- 0L
  abort_chunk <- function(text, options) {
    error_count <<- error_count + 1L
    stop(text, call. = FALSE)
  }
  evaluate_chunk <- function(input, ..., stop_on_error = 2L) {
    # knitr normally chooses stop_on_error from the authors' chunk options.
    withCallingHandlers(
      evaluate::evaluate(input, ..., stop_on_error = 2L),
      error = function(error) error_count <<- error_count + 1L
    )
  }
  install_hooks <- function(input) {
    knitr::opts_chunk$set(error = FALSE)
    knitr::knit_hooks$set(error = abort_chunk, evaluate = evaluate_chunk)
  }
  # Output formats can set their own hooks. Install ours again just before knitting.
  install_hooks(args[[1L]])
  setHook("rmarkdown.onKnit", install_hooks, action = "append")
  rmarkdown::render(
    args[[1L]], output_dir = args[[2L]], quiet = FALSE,
    knit_root_dir = if (length(args) == 5L) args[[5L]] else NULL,
    envir = new.env(parent = globalenv())
  )
  if (error_count != 0L) stop("R Markdown contained a chunk error.", call. = FALSE)
  base::writeLines(args[[3L]], args[[4L]], useBytes = TRUE)
})
