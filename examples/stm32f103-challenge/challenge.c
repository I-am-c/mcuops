/**
 * SPDX-License-Identifier: MIT
 * @file challenge.c
 * Polled USART1 bench fixture with a PC13 heartbeat LED.
 * Use the reset entry to start from the nominal 8 MHz HSI. Connect the
 * default TX/RX pins to a logic-level adapter and share ground.
 * Send PING, a space, 32 lowercase hex characters and LF.
 */

#include <stdbool.h>
#include <stdint.h>

#define REG32(address) (*(volatile uint32_t *)(address))

#define RCC_CR REG32(0x40021000U)
#define RCC_CFGR REG32(0x40021004U)
#define RCC_APB2ENR REG32(0x40021018U)
#define GPIOA_CRH REG32(0x40010804U)
#define GPIOA_BSRR REG32(0x40010810U)
#define GPIOC_CRH REG32(0x40011004U)
#define GPIOC_BSRR REG32(0x40011010U)
#define USART1_SR REG32(0x40013800U)
#define USART1_DR REG32(0x40013804U)
#define USART1_BRR REG32(0x40013808U)
#define USART1_CR1 REG32(0x4001380CU)
#define USART1_CR2 REG32(0x40013810U)
#define USART1_CR3 REG32(0x40013814U)
#define SYSTICK_CTRL REG32(0xE000E010U)
#define SYSTICK_LOAD REG32(0xE000E014U)
#define SYSTICK_VAL REG32(0xE000E018U)

#define HSI_ENABLE (1U << 0)
#define HSI_READY (1U << 1)
#define SYSCLK_SELECT_MASK (3U << 0)
#define SYSCLK_STATUS_MASK (3U << 2)
#define AHB_PRESCALER_MASK (15U << 4)
#define APB2_PRESCALER_MASK (7U << 11)
#define GPIOA_CLOCK (1U << 2)
#define GPIOC_CLOCK (1U << 4)
#define USART1_CLOCK (1U << 14)
#define HSI_HZ 8000000U
#define UART_BAUD 115200U
#define TICK_CYCLES (HSI_HZ / 2U)

#define TX_PIN 9U
#define RX_PIN 10U
#define LED_PIN 13U
#define PIN_CONFIG_SHIFT(pin) (((pin) - 8U) * 4U)
#define GPIO_AF_PUSH_PULL_2MHZ 10U
#define GPIO_INPUT_PULL 8U
#define GPIO_OUTPUT_PUSH_PULL_2MHZ 2U
#define LED_BIT (1U << LED_PIN)

#define UART_RX_ERRORS 0x0FU /* Parity, framing, noise and overrun. */
#define UART_RX_READY (1U << 5)
#define UART_TX_READY (1U << 7)
#define UART_ENABLE_8N1 ((1U << 13) | (1U << 3) | (1U << 2))
#define SYSTICK_ENABLE (1U << 0)
#define SYSTICK_CORE_CLOCK (1U << 2)
#define SYSTICK_COUNTFLAG (1U << 16)
#define TICK_DIGITS 10U
#define TICK_DIGIT_START 5U
#define NONCE_BYTES 32U
#define PREFIX_BYTES 5U
#define PING_LENGTH (PREFIX_BYTES + NONCE_BYTES)
#define INVALID_LINE (PING_LENGTH + 1U)

static void init_board(void)
{
    RCC_CR |= HSI_ENABLE;
    while ((RCC_CR & HSI_READY) == 0U)
    {
    }
    RCC_CFGR &= ~(SYSCLK_SELECT_MASK | AHB_PRESCALER_MASK | APB2_PRESCALER_MASK);
    while ((RCC_CFGR & SYSCLK_STATUS_MASK) != 0U)
    {
    }

    RCC_APB2ENR |= GPIOA_CLOCK | GPIOC_CLOCK | USART1_CLOCK;
    (void)RCC_APB2ENR;
    GPIOC_BSRR = LED_BIT; /* Inactive for the assumed active-low LED. */
    GPIOC_CRH = (GPIOC_CRH & ~(15U << PIN_CONFIG_SHIFT(LED_PIN)))
                | (GPIO_OUTPUT_PUSH_PULL_2MHZ << PIN_CONFIG_SHIFT(LED_PIN));
    GPIOA_BSRR = 1U << RX_PIN; /* Pull up an unconnected RX input. */
    GPIOA_CRH = (GPIOA_CRH & ~((15U << PIN_CONFIG_SHIFT(TX_PIN))
                              | (15U << PIN_CONFIG_SHIFT(RX_PIN))))
                | (GPIO_AF_PUSH_PULL_2MHZ << PIN_CONFIG_SHIFT(TX_PIN))
                | (GPIO_INPUT_PULL << PIN_CONFIG_SHIFT(RX_PIN));

    USART1_CR1 = 0U;
    USART1_CR2 = 0U;
    USART1_CR3 = 0U;
    USART1_BRR = (HSI_HZ + UART_BAUD / 2U) / UART_BAUD;
    USART1_CR1 = UART_ENABLE_8N1;

    SYSTICK_CTRL = 0U;
    SYSTICK_LOAD = TICK_CYCLES - 1U;
    SYSTICK_VAL = 0U;
    SYSTICK_CTRL = SYSTICK_CORE_CLOCK | SYSTICK_ENABLE;
}

static bool accept_byte(uint8_t byte, uint8_t *matched, char *nonce)
{
    if (byte == '\n')
    {
        bool is_ping = *matched == PING_LENGTH;
        *matched = 0U;
        return is_ping;
    }
    if (*matched < PREFIX_BYTES && byte == (uint8_t)"PING "[*matched])
    {
        ++*matched;
    }
    else if (*matched >= PREFIX_BYTES && *matched < PING_LENGTH
             && ((byte >= '0' && byte <= '9') || (byte >= 'a' && byte <= 'f')))
    {
        nonce[*matched - PREFIX_BYTES] = (char)byte;
        ++*matched;
    }
    else
    {
        *matched = INVALID_LINE;
    }
    return false;
}

static void format_tick(char *line, uint32_t sequence)
{
    unsigned int digit;

    for (digit = TICK_DIGITS; digit > 0U; --digit)
    {
        line[TICK_DIGIT_START + digit - 1U] = (char)('0' + sequence % 10U);
        sequence /= 10U;
    }
}

/* Reset_Handler calls directly. The program uses no initialized RAM sections. */
void uart_run(void)
{
    const char *tx = "MCUOPS_UART_BOOT\r\n";
    /* Set the buffer explicitly since the reset entry does not run a C runtime. */
    char tick_line[18];
    char input_nonce[NONCE_BYTES];
    char pending_nonce[NONCE_BYTES];
    char pong_line[PING_LENGTH + 3U];
    unsigned int index;
    uint32_t sequence = 0U;
    uint8_t matched = 0U;
    bool reply_pending = false;
    bool led_on = false;
    bool tick_pending = false;

    tick_line[0] = 'T';
    tick_line[1] = 'I';
    tick_line[2] = 'C';
    tick_line[3] = 'K';
    tick_line[4] = ' ';
    tick_line[15] = '\r';
    tick_line[16] = '\n';
    tick_line[17] = '\0';
    pong_line[0] = 'P';
    pong_line[1] = 'O';
    pong_line[2] = 'N';
    pong_line[3] = 'G';
    pong_line[4] = ' ';
    pong_line[PING_LENGTH] = '\r';
    pong_line[PING_LENGTH + 1U] = '\n';
    pong_line[PING_LENGTH + 2U] = '\0';
    init_board();

    for (;;)
    {
        uint32_t status = USART1_SR;

        if ((status & (UART_RX_READY | UART_RX_ERRORS)) != 0U)
        {
            /* Reading SR then DR clears receive errors. Discard the damaged line. */
            uint8_t byte = (uint8_t)USART1_DR;
            if ((status & UART_RX_ERRORS) != 0U)
            {
                matched = INVALID_LINE;
            }
            else if (accept_byte(byte, &matched, input_nonce) && !reply_pending)
            {
                for (index = 0U; index < NONCE_BYTES; ++index)
                {
                    pending_nonce[index] = input_nonce[index];
                }
                reply_pending = true;
            }
        }

        if ((SYSTICK_CTRL & SYSTICK_COUNTFLAG) != 0U)
        {
            led_on = !led_on;
            GPIOC_BSRR = led_on ? (LED_BIT << 16) : LED_BIT;
            ++sequence;
            tick_pending = true;
        }

        if ((status & UART_TX_READY) != 0U)
        {
            if (*tx == '\0' && tick_pending)
            {
                format_tick(tick_line, sequence);
                tx = tick_line;
                tick_pending = false;
            }
            else if (*tx == '\0' && reply_pending)
            {
                for (index = 0U; index < NONCE_BYTES; ++index)
                {
                    pong_line[PREFIX_BYTES + index] = pending_nonce[index];
                }
                tx = pong_line;
                reply_pending = false;
            }

            if (*tx != '\0')
            {
                USART1_DR = (uint8_t)*tx;
                ++tx;
            }
        }
    }
}
