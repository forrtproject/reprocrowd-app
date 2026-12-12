# Cohort analysis script for COVID-19 hospitalisation study

run_primary <- function(raw_cohort) {
  # Filter eligible adults and keep earliest record per individual
  cohort <- raw_cohort[raw_cohort$age >= 18, ]
  cohort <- cohort[order(cohort$person_id, cohort$index_date), ]
  cohort <- cohort[!duplicated(cohort$person_id), ]

  # Recode outcomes, exposures, and covariates
  cohort$hospitalised <- ifelse(cohort$hospitalised == "yes", 1L, 0L)
  cohort$vaccinated <- ifelse(cohort$vaccinated == "yes", 1L, 0L)
  cohort$sex <- relevel(factor(cohort$sex), ref = "Female")
  cohort$ethnicity <- relevel(factor(cohort$ethnicity), ref = "White")
  cohort$region <- relevel(factor(cohort$region), ref = "North East")
  cohort$age_c <- cohort$age - mean(cohort$age, na.rm = TRUE)

  options(contrasts = c("contr.treatment", "contr.poly"))

  # Primary logistic regression model
  model <- glm(
    hospitalised ~ vaccinated + age_c + sex + ethnicity,
    family = binomial(link = "logit"),
    data = cohort
  )

  estimate <- coef(model)
  standard_error <- sqrt(diag(vcov(model)))
  z_value <- estimate / standard_error
  p_value <- 2 * pnorm(abs(z_value), lower.tail = FALSE)

  primary_results <- data.frame(
    term = names(estimate),
    odds_ratio = exp(estimate),
    conf_low = exp(estimate - qnorm(0.975) * standard_error),
    conf_high = exp(estimate + qnorm(0.975) * standard_error),
    p_value = p_value,
    significant = p_value < 0.01
  )

  # Older adult subgroup check
  cohort_65 <- cohort[cohort$age >= 65, ]
  sensitivity_model <- glm(
    hospitalised ~ vaccinated + age_c + sex,
    family = binomial(link = "logit"),
    data = cohort_65
  )

  list(primary = primary_results, sensitivity_65 = summary(sensitivity_model))
}
