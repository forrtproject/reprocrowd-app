# The parent launches this driver with --vanilla, a clean env and an OS sandbox.
args <- commandArgs(trailingOnly = TRUE)
stopifnot(length(args) == 3L)

reject <- function(code, message) {
  stop(errorCondition(message, extraction_code = code))
}

plain <- function(x) {
  if (isS4(x) || !typeof(x) %in% c("NULL", "list", "logical", "integer", "double", "character"))
    reject("invalid_artifact", "RDS contains an unsupported R object.")
  classes <- attr(x, "class", exact = TRUE)
  if (isS4(classes)) reject("invalid_artifact", "RDS has an invalid class attribute.")
  if (is.character(classes)) attributes(classes) <- NULL  # no method dispatch on the class vector itself
  if (typeof(x) == "integer" && is.character(classes) && "factor" %in% classes) {  # is.integer() is FALSE for a factor
    levels <- attr(x, "levels", exact = TRUE)
    if (isS4(levels) || !is.character(levels)) reject("invalid_artifact", "RDS contains a malformed factor.")
    # A class or other attribute on the labels would change what indexing them does.
    attributes(levels) <- NULL
    codes <- x
    attributes(codes) <- NULL
    if (any(!is.na(codes) & (codes < 1L | codes > length(levels))))
      reject("invalid_artifact", "RDS contains an out-of-range factor level.")
    return(levels[codes])
  }
  attributes(x) <- NULL
  x
}

select_index <- function(selector, labels, size) {
  if (is.character(selector) && length(selector) == 1L && !is.na(selector)) {
    if (!nzchar(selector)) reject("missing_match", "An empty string does not name an RDS element.")
    if (!is.null(labels) && !is.character(labels))
      reject("invalid_artifact", "RDS labels must be character vectors.")
    matches <- which(!is.na(labels) & labels == selector)
    if (length(matches) > 1L) reject("ambiguous_match", "RDS label is duplicated.")
    if (!length(matches)) reject("missing_match", "RDS exact label was not found.")
    return(matches[[1L]])
  }
  if (!is.numeric(selector) || length(selector) != 1L || !is.finite(selector) ||
      selector != floor(selector) || selector < 1)
    reject("invalid_selector", "RDS indices must be positive integers.")
  if (selector > size) reject("missing_match", "RDS index is out of bounds.")
  as.integer(selector)
}

shape <- function(x) {
  # Read attributes directly. Remove all attributes before indexing a container
  # or its labels, including class attributes on individual columns.
  classes <- plain(attr(x, "class", exact = TRUE))
  if (!is.null(classes) && !is.character(classes))
    reject("invalid_artifact", "RDS has an invalid class attribute.")
  dims <- plain(attr(x, "dim", exact = TRUE))
  if ("data.frame" %in% classes) {
    columns <- plain(x)
    rows <- plain(attr(x, "row.names", exact = TRUE))
    labels <- plain(attr(x, "names", exact = TRUE))
    if (typeof(columns) != "list" || !typeof(rows) %in% c("integer", "character"))
      reject("invalid_artifact", "Malformed RDS data frame.")
    return(list(data = columns, dimensions = c(length(rows), length(columns)),
                labels = list(as.character(rows), labels), frame = TRUE,
                default_rows = .row_names_info(x, 1L) <= 0))
  }
  if (!is.null(dims)) {
    values <- plain(x)
    labels <- plain(attr(x, "dimnames", exact = TRUE))
    if (!is.atomic(values) || !is.integer(dims) || length(dims) != 2L ||
        anyNA(dims) || any(dims < 0L) || prod(dims) != length(values))
      reject("invalid_artifact", "RDS has an unsupported array shape.")
    if (is.null(labels)) labels <- list(NULL, NULL)
    if (typeof(labels) != "list" || length(labels) != 2L)
      reject("invalid_artifact", "Malformed RDS dimnames.")
    labels <- lapply(labels, plain)
    for (i in 1:2) {
      if (!is.null(labels[[i]]) && (!is.character(labels[[i]]) || length(labels[[i]]) != dims[[i]]))
        reject("invalid_artifact", "Malformed RDS dimnames.")
    }
    return(list(data = values, dimensions = dims, labels = labels, frame = FALSE))
  }
  NULL
}

element <- function(x, step) {
  if (!is.list(step) || is.null(names(step)) || anyDuplicated(names(step)))
    reject("invalid_selector", "Each RDS path step must be an object.")
  keys <- names(step)
  if (identical(keys, "key") || identical(keys, "index")) {
    values <- plain(x)
    if (is.null(values)) reject("missing_match", "RDS path cannot descend through NULL.")
    labels <- plain(attr(x, "names", exact = TRUE))
    key <- step[[1L]]
    if ((keys == "key" && !is.character(key)) || (keys == "index" && !is.numeric(key)))
      reject("invalid_selector", "RDS key and index steps require a string and integer, respectively.")
    index <- select_index(key, labels, length(values))
    if (keys == "key") return(base::`[[`(setNames(values, labels), key, exact = TRUE))
    return(values[[index]])
  }
  if (length(keys) != 2L || !setequal(keys, c("row", "col")))
    reject("invalid_selector", "RDS path steps must specify key, index, or row and col.")
  tab <- shape(x)
  if (is.null(tab)) reject("invalid_artifact", "RDS row and col require a data frame or matrix.")
  row <- select_index(step[["row"]], tab$labels[[1L]], tab$dimensions[[1L]])
  col <- select_index(step[["col"]], tab$labels[[2L]], tab$dimensions[[2L]])
  if (tab$frame) {
    column <- plain(tab$data[[col]])
    if (!is.atomic(column) || !is.null(attr(tab$data[[col]], "dim", exact = TRUE)) ||
        length(column) != tab$dimensions[[1L]])
      reject("invalid_artifact", "RDS data frame contains a non-atomic column.")
    return(column[[row]])
  }
  tab$data[[row + (col - 1) * tab$dimensions[[1L]]]]
}

emit <- function(x) {
  limit <- 1000000L
  tab <- shape(x)
  if (!is.null(tab)) {
    nr <- tab$dimensions[[1L]]
    nc <- tab$dimensions[[2L]]
    if ((nr + 1) * (nc + 1) > limit) reject("artifact_too_large", "RDS table exceeds the cell limit.")
    columns <- if (tab$frame) lapply(tab$data, plain) else
      lapply(seq_len(nc), function(col) tab$data[seq_len(nr) + (col - 1) * nr])
    if (any(vapply(columns, function(col) !is.atomic(col) || length(col) != nr, logical(1L))) ||
        (tab$frame && any(vapply(tab$data, function(col) !is.null(attr(col, "dim", exact = TRUE)), logical(1L)))))
      reject("invalid_artifact", "RDS data frame contains a non-atomic column.")
    row_labels <- if (isTRUE(tab$default_rows)) NULL else tab$labels[[1L]]
    col_labels <- tab$labels[[2L]]
    if ((!is.null(row_labels) && (!is.character(row_labels) || length(row_labels) != nr)) ||
        (!is.null(col_labels) && (!is.character(col_labels) || length(col_labels) != nc)))
      reject("invalid_artifact", "RDS table has malformed labels.")
    result <- lapply(seq_len(nr), function(row) {
      cells <- lapply(columns, function(col) as_cell(col[[row]], table = TRUE))
      if (is.null(row_labels)) cells else c(list(row_labels[[row]]), cells)
    })
    if (!is.null(col_labels)) {
      header <- as.list(col_labels)
      if (!is.null(row_labels)) header <- c(list(""), header)
      result <- c(list(header), result)
    }
    return(list(table = result))
  }
  value <- plain(x)
  if (!is.atomic(value) && !is.null(value))
    reject("invalid_artifact", "RDS path must resolve to plain atomic data or a table.")
  if (length(value) > limit) reject("artifact_too_large", "RDS vector exceeds the value limit.")
  if (is.null(value) || length(value) == 1L) return(list(value = as_cell(value)))
  list(value = lapply(value, as_cell))
}

as_cell <- function(x, table = FALSE) {
  if (!is.null(x) && (is.na(x) || (is.numeric(x) && !is.finite(x)))) return(NULL)
  if (!is.null(x) && is.logical(x) && table) return(if (x) "TRUE" else "FALSE")
  x
}

encode <- function(x) {
  if (is.null(x)) return("null")
  if (is.double(x)) {
    # jsonlite's digits = NA uses 15 significant digits. IEEE-754 doubles need
    # up to 17 for round-tripping, so emit these finite scalars as JSON numbers.
    return(sprintf("%.17g", x))
  }
  if (!is.list(x)) return(jsonlite::toJSON(x, auto_unbox = TRUE, digits = NA, na = "null"))
  entries <- vapply(x, encode, character(1L))
  if (is.null(names(x))) return(paste0("[", paste(entries, collapse = ","), "]"))
  keys <- vapply(names(x), encode, character(1L))
  paste0("{", paste0(keys, ":", entries, collapse = ","), "}")
}

# A small compressed file can expand without limit. Count the serialized bytes before
# unserializing; gzfile() reads gzip, bzip2, xz and uncompressed files alike.
MAX_SERIALIZED <- 256 * 1024 * 1024
check_size <- function(file) {
  con <- gzfile(file, "rb")
  on.exit(close(con))
  total <- 0
  repeat {
    chunk <- readBin(con, "raw", 8 * 1024 * 1024)
    if (!length(chunk)) break
    total <- total + length(chunk)
    if (total > MAX_SERIALIZED) reject("artifact_too_large", "RDS expands beyond 256 MiB.")
  }
}

eval_one <- function(object, path) {
  tryCatch({
    if (!is.list(path) || !is.null(names(path)))
      reject("invalid_selector", "RDS selector must be a path array.")
    cur <- object
    for (step in path) cur <- element(cur, step)
    emit(cur)
  }, error = function(error) {
    code <- if (is.null(error$extraction_code)) "invalid_artifact" else error$extraction_code
    list(error_code = code, error_detail = conditionMessage(error))
  })
}

result <- tryCatch({
  spec <- jsonlite::fromJSON(args[[2L]], simplifyVector = FALSE)
  if (is.list(spec) && identical(names(spec), "batch")) {
    paths <- spec[["batch"]]
    if (!is.list(paths) || !is.null(names(paths)))
      reject("invalid_selector", "RDS batch selector must be an array of paths.")
    check_size(args[[1L]])
    object <- readRDS(args[[1L]])
    list(results = lapply(paths, function(path) eval_one(object, path)))
  } else {
    if (!is.list(spec) || !is.null(names(spec)))
      reject("invalid_selector", "RDS selector must be a path array.")
    check_size(args[[1L]])
    object <- readRDS(args[[1L]])
    for (step in spec) object <- element(object, step)
    emit(object)
  }
}, error = function(error) {
  code <- if (is.null(error$extraction_code)) "invalid_artifact" else error$extraction_code
  list(error_code = code, error_detail = conditionMessage(error))
})
writeLines(encode(result), args[[3L]], useBytes = TRUE)
